"""Web Intelligence answers only the person at this machine, asking now.

`web_intelligence` reads what one browser tab loaded -- the person's own
browsing -- and `setup` mints a credential. A full grant set does not say "the
person asked": the scheduler and a fired monitor run with `LOCAL_GRANTS` too.
So the intent is in `LIVE_TURN_ONLY`, and `actions.execute()` refuses it unless
`core.principal.live_turn` reads True for that dispatch and the dispatch is not
a planner step.

What this file pins, path by path:

  - the flag defaults to False, and an unset flag refuses (fail closed);
  - it is True only across main.py's one direct dispatch, and `execute()`
    consumes it, so a task or thread the handler starts copies False;
  - every background turn (`run_turn`) starts not live, even if begun from
    inside a live dispatch;
  - planner steps, one-step plans and taught procedures run not live, and a
    planner step is refused even if the flag were True;
  - a device is live only on the loopback listener: the route, the runtime,
    the queue item and the pipeline each carry that, and each defaults False;
  - an offer replay -- words the model wrote -- is never live;
  - a raised tailnet device and a tailnet device are refused for their own
    reasons as well.

Run with:  py -3.11 -m pytest tests/test_web_intelligence_live_turn.py -v
"""
from __future__ import annotations

import ast
import asyncio
import contextlib
import contextvars
import pathlib
import sys
import threading
import warnings

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import assistant.actions as actions  # noqa: E402
from assistant.actions.registry import tool_registry  # noqa: E402
from assistant.core.capabilities import Capability  # noqa: E402
from assistant.core.principal import live_dispatch, live_turn, not_live  # noqa: E402

# The harness that runs one real turn through main.py with only the edges
# stubbed. Imported, not copied, so a fix to it reaches this file too.
from tests.test_6a5_predispatch_gate import turn  # noqa: E402,F401

_MAIN_PY = _ROOT / "assistant" / "main.py"
_NOT_LIVE = actions._REFUSAL_NOT_LIVE
_RAN = "web intelligence handler ran"


def _tailnet():
    from assistant.io.api.policy import POLICIES
    return POLICIES["tailnet"]


@contextlib.contextmanager
def authority(grants, principal, raise_context):
    """Install one turn's authority in the order main.py does, and reset it."""
    p = actions.set_principal(principal)
    r = actions.set_raise_context(raise_context)
    g = actions.set_grants(grants)
    try:
        yield
    finally:
        actions.current_grants.reset(g)
        actions.current_raise_context.reset(r)
        actions.current_principal.reset(p)


def local():
    return authority(actions.LOCAL_GRANTS, actions.LOCAL_PRINCIPAL,
                     actions.LOCAL_RAISE_CONTEXT)


@pytest.fixture
def handler(monkeypatch):
    """The real gate, a recording handler behind it."""
    calls: list[dict] = []

    async def _record(params, llm_response="", bridge=None, **kw):
        calls.append({"params": params, "live": live_turn.get()})
        return _RAN

    monkeypatch.setitem(tool_registry._entries, "web_intelligence", _record)
    return calls


def _wi(**kw):
    return actions.execute("web_intelligence", {"mode": "status"}, "", None, **kw)


# ─── the flag itself ─────────────────────────────────────────────────────────

def test_the_flag_defaults_to_false_in_a_fresh_context():
    assert contextvars.Context().run(live_turn.get) is False


def test_live_dispatch_sets_true_only_for_exactly_true():
    """`at_this_machine` arrives through a queue tuple; a truthy non-bool --
    a string, a 1 -- must not count."""
    for value in (True, 1, "True", object(), None, False):
        with live_dispatch(value):
            assert live_turn.get() is (value is True), value
    assert live_turn.get() is False


def test_not_live_clears_and_restores():
    with live_dispatch(True):
        with not_live():
            assert live_turn.get() is False
        assert live_turn.get() is True


# ─── the gate in actions.execute() ───────────────────────────────────────────

@pytest.mark.asyncio
async def test_full_local_authority_without_the_flag_is_refused(handler):
    """What the scheduler and a fired monitor hold. Isolated: grants, principal
    and raise context all allow, so only the live-turn gate can refuse."""
    with local():
        reply = await _wi()
    assert reply == _NOT_LIVE
    assert handler == []


@pytest.mark.asyncio
async def test_the_live_direct_dispatch_runs(handler):
    with local(), live_dispatch(True):
        reply = await _wi()
    assert reply == _RAN
    assert len(handler) == 1


@pytest.mark.asyncio
async def test_a_planner_step_is_refused_even_with_the_flag_set(handler):
    """The second, independent reason: `_from_planner`. Every planned path
    passes it, so a leaked True still could not reach the handler."""
    with local(), live_dispatch(True):
        reply = await _wi(_from_planner=True)
    assert reply == _NOT_LIVE
    assert handler == []


@pytest.mark.asyncio
async def test_the_refusal_is_recognised_as_a_refusal():
    """The planner's `_step_failed` and the turn's outcome read refusals
    through `is_capability_refusal`; a sentence it does not know would be
    reported as a step that worked."""
    from assistant.actions.planner.planner import _step_failed
    assert actions.is_capability_refusal(_NOT_LIVE)
    assert _step_failed(_NOT_LIVE)


@pytest.mark.asyncio
async def test_other_intents_do_not_need_the_flag(monkeypatch):
    """The gate is a table, not a blanket: a non-listed intent runs not live."""
    async def _time(params, llm_response="", bridge=None, **kw):
        return "noon"
    monkeypatch.setitem(tool_registry._entries, "get_time", _time)
    with local():
        assert await actions.execute("get_time", {}, "") == "noon"


@pytest.mark.asyncio
async def test_the_handler_itself_sees_false(handler):
    """`execute()` consumes the flag before its first await."""
    with local(), live_dispatch(True):
        await _wi()
    assert handler[0]["live"] is False


@pytest.mark.asyncio
async def test_the_flag_is_spent_by_the_dispatch_and_gone_after(handler):
    """Consumed, not lent: a second dispatch in the same window -- nothing
    does that, but a refactor could -- is not live either."""
    with local():
        with live_dispatch(True):
            assert await _wi() == _RAN
            assert live_turn.get() is False
            assert await _wi() == _NOT_LIVE
        assert live_turn.get() is False


@pytest.mark.asyncio
async def test_a_task_started_by_the_handler_is_not_live(monkeypatch):
    """A task copies the context at creation. Started inside a live dispatch
    by the handler, it must still be refused -- and so must one that waits
    until after the turn's flag is long gone."""
    results: dict = {}
    first = asyncio.Event()

    async def _spawning(params, llm_response="", bridge=None, **kw):
        if params.get("mode") == "status":
            async def _later():
                results["seen"] = live_turn.get()
                results["reply"] = await actions.execute(
                    "web_intelligence", {"mode": "probe"}, "")
                first.set()
            results["task"] = asyncio.get_running_loop().create_task(_later())
            return "spawned"
        return _RAN

    monkeypatch.setitem(tool_registry._entries, "web_intelligence", _spawning)
    with local(), live_dispatch(True):
        assert await _wi() == "spawned"
        await asyncio.wait_for(first.wait(), 5)
    assert results["seen"] is False
    assert results["reply"] == _NOT_LIVE


@pytest.mark.asyncio
async def test_a_thread_started_by_the_handler_is_not_live(monkeypatch):
    seen: dict = {}

    async def _threading(params, llm_response="", bridge=None, **kw):
        ctx = contextvars.copy_context()
        t = threading.Thread(target=lambda: seen.update(v=ctx.run(live_turn.get)))
        t.start()
        t.join(5)
        await asyncio.to_thread(lambda: seen.update(w=live_turn.get()))
        return _RAN

    monkeypatch.setitem(tool_registry._entries, "web_intelligence", _threading)
    with local(), live_dispatch(True):
        await _wi()
    assert seen == {"v": False, "w": False}


@pytest.mark.asyncio
async def test_a_nested_dispatch_from_a_handler_is_refused(monkeypatch):
    """`file_ops` dispatches `code_executor` from inside a handler; any handler
    that dispatched this intent would be refused the same way."""
    replies: list = []

    async def _outer(params, llm_response="", bridge=None, **kw):
        replies.append(await actions.execute("web_intelligence", {"mode": "x"}, ""))
        return "outer"

    monkeypatch.setitem(tool_registry._entries, "get_time", _outer)
    with local(), live_dispatch(True):
        await actions.execute("get_time", {}, "")
    assert replies == [_NOT_LIVE]


# ─── devices: refused for their own reasons too ──────────────────────────────

@pytest.mark.asyncio
async def test_a_tailnet_device_is_refused(handler):
    policy = _tailnet()
    grants = frozenset(Capability) & policy.ceiling
    ctx = actions.RaiseContext(issued=frozenset(Capability),
                               raisable=policy.raisable, ceiling=policy.ceiling)
    with authority(grants, "device:phone", ctx):
        reply = await _wi()
    assert reply != _RAN and handler == []


@pytest.mark.asyncio
async def test_a_raised_tailnet_device_is_refused_even_if_it_were_live(handler):
    """The raise lifts EXECUTE for now; the intent persists authority (setup
    mints a credential), so the durable gate refuses before the live one is
    even asked."""
    policy = _tailnet()
    assert Capability.EXECUTE in policy.raisable, "fixture assumption moved"
    grants = (frozenset(Capability) & policy.ceiling) | {Capability.EXECUTE}
    ctx = actions.RaiseContext(issued=frozenset(Capability),
                               raisable=policy.raisable, ceiling=policy.ceiling)
    with authority(grants, "device:phone", ctx), live_dispatch(True):
        reply = await _wi()
    assert reply != _RAN and handler == []
    assert reply != _NOT_LIVE, "refused, but by the wrong gate"


# ─── background turns ────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_scheduled_or_monitor_turn_is_refused(handler):
    """`run_local_intent` is what the event bus calls, and the scheduler calls
    `run_turn` the same way: full local authority, never live."""
    from assistant.brain.turn import run_local_intent
    reply = await run_local_intent(intent="web_intelligence",
                                   params={"mode": "status"}, label="probe")
    assert reply == _NOT_LIVE and handler == []


@pytest.mark.asyncio
async def test_a_background_turn_begun_inside_a_live_dispatch_is_not_live(handler):
    """`run_turn` starts every turn not live, so even a turn begun while the
    flag is True -- nothing does that today -- cannot copy it."""
    from assistant.brain.turn import run_local_intent
    with live_dispatch(True):
        reply = await run_local_intent(intent="web_intelligence",
                                       params={"mode": "status"}, label="probe")
    assert reply == _NOT_LIVE and handler == []


# ─── planned and taught steps ────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_planner_step_dispatches_not_live(monkeypatch):
    from assistant.actions.planner.executor import execute_step
    from assistant.actions.planner.planner import Plan, PlanStep

    seen: list = []

    async def _execute(intent, params, llm_response="", bridge=None, **kw):
        seen.append((intent, live_turn.get(), kw.get("_from_planner")))
        return "ok"

    monkeypatch.setattr(actions, "execute", _execute)
    step = PlanStep(step_id=1, tool="web_intelligence", goal="check the watch")
    with live_dispatch(True):
        await execute_step(step, Plan(original_goal="g", steps=[step]), llm_func=None)
    assert seen, "the step never reached dispatch -- walked nothing"
    assert seen == [("web_intelligence", False, True)]


@pytest.mark.asyncio
async def test_a_one_step_plan_dispatches_not_live(monkeypatch):
    from assistant.brain import plan_runner

    seen: list = []

    async def _execute(intent, params, llm_response="", bridge=None, **kw):
        seen.append((intent, live_turn.get(), kw.get("_from_planner")))
        return "done"

    async def _no_model(*a, **k):
        return "__LLM_UNAVAILABLE__"

    monkeypatch.setattr(actions, "execute", _execute)
    import assistant.llm.contracts as contracts
    monkeypatch.setattr(contracts, "ask_for_synthesis", _no_model)
    with live_dispatch(True):
        await plan_runner._bypass("web_intelligence", "check", "check", {}, "", None)
    assert seen == [("web_intelligence", False, True)]


@pytest.mark.asyncio
async def test_a_taught_procedure_runs_not_live(monkeypatch):
    """No step dispatches an intent today; the procedure is run not live so
    the first one that does cannot inherit the turn's flag."""
    import assistant.procedure_executor as pe

    seen: list = []

    async def _steps(proc, original_text):
        seen.append(live_turn.get())
        return pe.ProcedureResult(message="ok")

    monkeypatch.setattr(pe, "_run_procedure_steps", _steps)
    with live_dispatch(True):
        await pe.run_procedure_detailed({"name": "p", "steps": []}, "x")
    assert seen == [False]


# ─── who is at this machine: the queue item ──────────────────────────────────

def test_the_item_says_who_is_here():
    from assistant import main as m
    here = m._at_this_machine_for_item
    assert here(("stt", "x")) is True
    assert here(("chat", "x")) is True
    assert here(("studio", "x")) is False
    assert here(("studio", "x", frozenset(), "device:a")) is False
    assert here(("studio", "x", frozenset(), "device:a", None)) is False
    assert here(("studio", "x", frozenset(), "device:a", None, True)) is True
    for value in ("True", 1, object(), None, False):
        assert here(("studio", "x", frozenset(), "device:a", None, value)) is False
    assert here(("something-new", "x", frozenset(), "p", None, True)) is False


@pytest.mark.asyncio
async def test_the_studio_queue_carries_the_slot_only_when_true(monkeypatch):
    from assistant import main as m
    import queue
    q: queue.Queue = queue.Queue()
    monkeypatch.setattr(m, "_input_queue", q)

    for flag in (False, True):
        d = m._StudioDispatch()
        await d.submit("hi", frozenset(), "device:a", at_this_machine=flag)
        item = q.get_nowait()
        assert m._at_this_machine_for_item(item) is flag, item
    d = m._StudioDispatch()
    await d.submit("hi", frozenset(), "device:a")
    assert m._at_this_machine_for_item(q.get_nowait()) is False


@pytest.mark.asyncio
async def test_the_live_runtime_passes_it_on_only_when_true():
    from assistant.actions.studio_runtime import LiveChatRuntime

    got: list = []

    class _Dispatch:
        async def submit(self, text, grants, principal, **kw):
            got.append(kw.get("at_this_machine", False))
            return ("t", "c", True, "")

    rt = LiveChatRuntime(_Dispatch())
    await rt.send("x", frozenset(), "device:a")
    await rt.send("x", frozenset(), "device:a", at_this_machine=True)
    await rt.send("x", frozenset(), "device:a", at_this_machine="yes")
    assert got == [False, True, False]


# ─── who is at this machine: the route ───────────────────────────────────────

def _chat_on(policy_name: str):
    from assistant.io.api.app import create_app
    from assistant.io.api.security import COOKIE_NAME, CSRF_HEADER
    from assistant.io.api.vault import TokenVault
    from tests.fakes.api_client import ApiTestClient, DEV_ORIGINS
    from tests.fakes.studio_runtime import build_fake_runtime
    from tests.test_6b_listener_matrix import ALL_LISTENERS, LISTENER_PORTS
    import tempfile

    vault = TokenVault(pathlib.Path(tempfile.mkdtemp(prefix="wi-vault-")))
    token = vault.issue("studio", frozenset(Capability))
    runtime = build_fake_runtime()
    app = create_app(runtime, vault, origins=list(DEV_ORIGINS),
                     listener_policies=dict(ALL_LISTENERS))
    client = ApiTestClient(
        app, base_url=f"http://127.0.0.1:{LISTENER_PORTS[policy_name]}")
    client.cookies.set(COOKIE_NAME, token)
    response = client.post("/v1/chat", json={"text": "check the watch"},
                           headers={CSRF_HEADER: "1"})
    return response, runtime


def test_studio_on_the_loopback_listener_is_at_this_machine():
    response, runtime = _chat_on("local")
    assert response.status_code == 202, response.text
    assert runtime.chat.sent_at_this_machine == [True]


@pytest.mark.parametrize("policy_name", ["tailnet", "funnel"])
def test_studio_over_a_tunnel_is_not(policy_name):
    response, runtime = _chat_on(policy_name)
    assert response.status_code == 202, response.text
    assert runtime.chat.sent_at_this_machine == [False]


# ─── main.py: where the flag is set ──────────────────────────────────────────

def _main_tree():
    return ast.parse(_MAIN_PY.read_text(encoding="utf-8"))


def test_main_sets_the_flag_around_exactly_one_dispatch():
    """One `with _live_dispatch(...)`, in `_turn_pipeline`, holding exactly
    one statement: the direct `execute_action(intent_result.intent, ...)`.
    Widening it -- to the planner branch, a pending answer, the whole turn --
    is what the narrow window exists to prevent."""
    tree = _main_tree()
    withs = [n for n in ast.walk(tree)
             if isinstance(n, (ast.With, ast.AsyncWith))
             and any("live_dispatch" in ast.unparse(i.context_expr)
                     for i in n.items)]
    assert len(withs) == 1, f"expected one live window, found {len(withs)}"
    w = withs[0]

    pipeline = [n for n in ast.walk(tree)
                if isinstance(n, ast.AsyncFunctionDef) and n.name == "_turn_pipeline"]
    assert len(pipeline) == 1
    assert any(n is w for n in ast.walk(pipeline[0])), "window is outside the pipeline"

    assert len(w.items) == 1
    assert ast.unparse(w.items[0].context_expr) == \
        "_live_dispatch(at_this_machine and (not replayed))"
    assert len(w.body) == 1, "the live window holds more than the dispatch"
    call = w.body[0].value
    assert isinstance(call, ast.Await)
    assert ast.unparse(call.value.func) == "execute_action"
    assert ast.unparse(call.value.args[0]) == "intent_result.intent"


def test_nothing_else_in_the_tree_sets_the_flag_true():
    """`live_turn.set(` appears only in `core/principal.py` (the two context
    managers) and `actions/__init__.py` (where it is consumed, to False)."""
    hits = []
    for path in (_ROOT / "assistant").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if "live_turn.set(" in text or "_live_turn.set(" in text:
            hits.append(path.relative_to(_ROOT).as_posix())
    assert hits, "walked nothing"
    assert sorted(hits) == ["assistant/actions/__init__.py",
                            "assistant/core/principal.py"]
    src = (_ROOT / "assistant" / "actions" / "__init__.py").read_text(encoding="utf-8")
    assert "_live_turn.set(False)" in src
    assert src.count("_live_turn.set(") == 1


def _references(tree: ast.AST, name: str) -> "tuple[list[str], int]":
    """Every way a module can reach `name`, and how many calls it makes.

    Reached: an import of it (under any alias), an attribute of that name
    (`principal.live_dispatch`), a bare name, or the string itself
    (`getattr(principal, "live_dispatch")`). Calls: to the name, to any alias
    it was imported under, or to the attribute.
    """
    aliases = {name}
    kinds: list[str] = []
    for n in ast.walk(tree):
        if isinstance(n, ast.alias) and n.name.split(".")[-1] == name:
            aliases.add(n.asname or name)
            kinds.append("import")
        elif isinstance(n, ast.Attribute) and n.attr == name:
            kinds.append("attribute")
        elif isinstance(n, ast.Constant) and n.value == name:
            kinds.append("string")
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name:
            kinds.append("definition")
    calls = 0
    for n in ast.walk(tree):
        if isinstance(n, ast.Call):
            f = n.func
            if (isinstance(f, ast.Name) and f.id in aliases) or (
                    isinstance(f, ast.Attribute) and f.attr == name):
                calls += 1
    names = [n for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id in aliases]
    kinds += ["name"] * len(names)
    return kinds, calls


def _tree_references(name: str) -> "dict[str, tuple[list[str], int]]":
    found = {}
    walked = 0
    for path in (_ROOT / "assistant").rglob("*.py"):
        walked += 1
        # Other modules' own escape-sequence warnings are not this test's.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            warnings.simplefilter("ignore", DeprecationWarning)
            tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        kinds, calls = _references(tree, name)
        if kinds or calls:
            found[path.relative_to(_ROOT).as_posix()] = (kinds, calls)
    assert walked > 100, f"walked {walked} files"
    return found


def _live_dispatch_violations(found: "dict[str, tuple[list[str], int]]") -> list[str]:
    """What is wrong with where `live_dispatch` is reachable from. Empty when
    it is defined in `core/principal.py` and called once, from main.py, and
    reached from nowhere else."""
    bad = []
    for path, (kinds, calls) in found.items():
        if path == "assistant/core/principal.py":
            if calls or kinds != ["definition"]:
                bad.append(f"{path}: {kinds}, {calls} call(s)")
        elif path == "assistant/main.py":
            # Exactly one import and one use of the imported name, and that use
            # is the call: `ld2 = _live_dispatch` or handing it to another
            # module would add a reference and is refused here.
            if calls != 1 or sorted(kinds) != ["import", "name"]:
                bad.append(f"{path}: {kinds}, {calls} call(s); expected one "
                           f"import and one call")
        else:
            bad.append(f"{path}: reaches live_dispatch ({kinds}, {calls} call(s))")
    if "assistant/core/principal.py" not in found:
        bad.append("the definition moved")
    if "assistant/main.py" not in found:
        bad.append("main.py no longer sets the flag")
    return bad


def test_only_main_py_ever_sets_the_flag_true():
    """`live_dispatch(...)` is the one way to make `live_turn` True. A second
    caller anywhere -- the scheduler, the event bus, a handler -- would make
    background work read as the person asking, and the main.py-only AST test
    above would not see it."""
    found = _tree_references("live_dispatch")
    assert found, "walked nothing"
    assert _live_dispatch_violations(found) == []


@pytest.mark.parametrize("planted", [
    "from .core.principal import live_dispatch\nwith live_dispatch(True):\n    pass\n",
    "from .core.principal import live_dispatch as ld\nwith ld(True):\n    pass\n",
    "from .core import principal\nwith principal.live_dispatch(True):\n    pass\n",
    "from .core import principal\nf = getattr(principal, 'live_dispatch')\n",
])
def test_the_sweep_sees_a_planted_caller(planted):
    """The sweep is only evidence if it catches one. Each shape planted in a
    module other than main.py must be reported."""
    found = _tree_references("live_dispatch")
    kinds, calls = _references(ast.parse(planted), "live_dispatch")
    assert kinds or calls
    found["assistant/scheduler.py"] = (kinds, calls)
    assert any("scheduler.py" in v for v in _live_dispatch_violations(found))


def test_a_second_call_in_main_is_caught():
    found = _tree_references("live_dispatch")
    kinds, calls = found["assistant/main.py"]
    found["assistant/main.py"] = (kinds, calls + 1)
    assert _live_dispatch_violations(found)


@pytest.mark.parametrize("planted", [
    # Rebound, then called twice -- still "one" call through the alias.
    "from .core.principal import live_dispatch as _live_dispatch\n"
    "ld2 = _live_dispatch\n"
    "with _live_dispatch(True):\n    pass\n",
    # Handed to another module.
    "from .core.principal import live_dispatch as _live_dispatch\n"
    "with _live_dispatch(True):\n    pass\n"
    "helper.install(_live_dispatch)\n",
])
def test_main_may_only_import_it_and_call_it_once(planted):
    found = _tree_references("live_dispatch")
    found["assistant/main.py"] = _references(ast.parse(planted), "live_dispatch")
    assert any("main.py" in v for v in _live_dispatch_violations(found))


_LIVE_TURN_READERS = frozenset({"assistant/core/principal.py",
                                "assistant/actions/__init__.py"})


def _live_turn_violations(found) -> list[str]:
    bad = [f"{p}: reaches live_turn ({kinds})"
           for p, (kinds, _) in found.items() if p not in _LIVE_TURN_READERS]
    bad += [f"{p} no longer reaches live_turn" for p in _LIVE_TURN_READERS
            if p not in found]
    return bad


def test_only_principal_and_dispatch_touch_the_flag_itself():
    """The ContextVar can be set directly under any name. Only the module that
    owns it and the one that consumes it may reach it at all; everyone else
    goes through `live_dispatch` / `not_live`."""
    found = _tree_references("live_turn")
    assert found, "walked nothing"
    assert _live_turn_violations(found) == []


@pytest.mark.parametrize("planted", [
    "from ..core.principal import live_turn as flag\nflag.set(True)\n",
    "from ..core import principal\nprincipal.live_turn.set(True)\n",
    "from ..core import principal\ngetattr(principal, 'live_turn').set(True)\n",
])
def test_the_flag_sweep_sees_a_planted_setter(planted):
    found = _tree_references("live_turn")
    found["assistant/automation/event_bus.py"] = _references(
        ast.parse(planted), "live_turn")
    assert any("event_bus.py" in v for v in _live_turn_violations(found))


def test_the_re_export_is_reached_only_where_it_is_bound():
    """`actions/__init__.py` binds the flag as `_live_turn`. The `live_turn`
    sweep above matches neither `from ..actions import _live_turn` nor
    `actions._live_turn.set(True)`, so the alias gets its own sweep: only the
    module that binds it may reach it."""
    found = _tree_references("_live_turn")
    assert found, "walked nothing"
    assert set(found) == {"assistant/actions/__init__.py"}, found


@pytest.mark.parametrize("planted", [
    "from ..actions import _live_turn as f\nf.set(True)\n",
    "from .. import actions\nactions._live_turn.set(True)\n",
    "from .. import actions\ngetattr(actions, '_live_turn').set(True)\n",
])
def test_the_re_export_sweep_sees_a_planted_setter(planted):
    kinds, calls = _references(ast.parse(planted), "_live_turn")
    assert kinds, "the sweep does not see this shape"
    found = _tree_references("_live_turn")
    found["assistant/scheduler.py"] = (kinds, calls)
    assert set(found) != {"assistant/actions/__init__.py"}


def test_the_not_live_sites_are_all_still_there():
    """`not_live()` only ever narrows, so a new caller is harmless; losing one
    of these is not. Each is a separate reason a non-live path reads False."""
    found = _tree_references("not_live")
    assert found, "walked nothing"
    callers = {path for path, (_, calls) in found.items() if calls}
    assert {"assistant/brain/turn.py", "assistant/actions/planner/executor.py",
            "assistant/brain/plan_runner.py",
            "assistant/procedure_executor.py"} <= callers, callers


@pytest.mark.asyncio
async def test_the_first_pass_is_live_and_an_offer_replay_is_not(monkeypatch):
    from assistant import main as m
    from assistant.core.offer import Replay

    passes: list = []

    async def _pipeline(source, text, bridge, stt_ms=None, replayed=False,
                        at_this_machine=False):
        passes.append((replayed, at_this_machine))
        return Replay("open the add-on") if not replayed else None

    monkeypatch.setattr(m, "_turn_pipeline", _pipeline)
    await m.process_text_from_queue("stt", "yes", None, grants=frozenset(),
                                    principal=actions.LOCAL_PRINCIPAL,
                                    at_this_machine=True)
    assert passes == [(False, True), (True, False)]


@pytest.mark.asyncio
async def test_the_queue_consumer_hands_the_pipeline_the_item_answer(monkeypatch):
    from assistant import main as m

    seen: list = []

    async def _process(source, text, bridge, stt_ms=None, grants=None,
                       principal=None, raise_context=None, at_this_machine=False):
        seen.append(at_this_machine)

    monkeypatch.setattr(m, "process_text_from_queue", _process)
    monkeypatch.setattr(m, "_publish_turn_status", lambda *a, **k: None)
    monkeypatch.setattr(m, "_studio_dispatch", None)
    await m._process_one_queued_item(("studio", "x", frozenset(), "device:a"), None)
    await m._process_one_queued_item(
        ("studio", "x", frozenset(), "device:a", None, True), None)
    await m._process_one_queued_item(("chat", "x"), None)
    assert seen == [False, True, True]


# ─── one real turn through main.py ───────────────────────────────────────────

async def _real_turn(turn, monkeypatch, *, source, grants, principal,
                     at_this_machine, raise_context=actions.LOCAL_RAISE_CONTEXT):
    from assistant import main as m
    from assistant.intent import IntentResult

    async def _detect(*a, **k):
        return IntentResult(intent="web_intelligence", response="",
                            params={"mode": "undo"})

    monkeypatch.setattr(m, "detect_intent", _detect)
    monkeypatch.setattr(m.regex_router, "pre_route", lambda t: None)

    class _Bridge:
        async def send_command(self, *a, **k):
            pass

        async def send_thought(self, *a, **k):
            pass

    await asyncio.wait_for(m.process_text_from_queue(
        source, "is the add-on watching", _Bridge(), grants=grants,
        principal=principal, raise_context=raise_context,
        at_this_machine=at_this_machine), 30)
    # A Studio reply is not spoken (`test_remote_turns_are_not_spoken`), so
    # read what the turn saved as well as what it said.
    return " ".join(str(s) for s in turn.spoken) + " " + repr(turn.saved)


@pytest.mark.asyncio
async def test_a_voice_turn_reaches_the_handler(turn, monkeypatch, handler):
    said = await _real_turn(turn, monkeypatch, source="stt",
                            grants=actions.LOCAL_GRANTS,
                            principal=actions.LOCAL_PRINCIPAL,
                            at_this_machine=True)
    assert len(handler) == 1, said
    assert _RAN in said


@pytest.mark.asyncio
async def test_the_same_turn_not_at_this_machine_is_refused(turn, monkeypatch, handler):
    """Same grants, same principal, same words: only the flag differs."""
    said = await _real_turn(turn, monkeypatch, source="studio",
                            grants=actions.LOCAL_GRANTS,
                            principal="device:a",
                            at_this_machine=False)
    assert handler == []
    assert _NOT_LIVE in said
