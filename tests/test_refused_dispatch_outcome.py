"""A dispatch the capability gate refused is recorded as refused, not success.

The defect, from a live test: a tunnel-paired phone asked for `code_executor`
and got "That needs the execute permission, which this device doesn't have."
-- and the telemetry row said `action_outcome = 'success'`. The pre-dispatch
branches already wrote `"refused"` through `_gate`; the dispatch sites wrote
`"success"` for anything that was not a failure or an uncertainty, and a refusal
comes back as an ordinary string, so it was neither.

The row is what the correction detector reads, and it is what a Task's final
status is derived from, so a refusal recorded as success was wrong in two
places at once.

Run with:  py -3.11 -m pytest tests/test_refused_dispatch_outcome.py -v
"""
import ast
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from assistant.core.capabilities import Capability  # noqa: E402


def _main():
    from assistant import main as main_mod
    return main_mod


# ─── the outcome ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("capability", list(Capability),
                         ids=lambda c: c.value)
def test_every_refusal_sentence_is_recorded_as_refused(capability):
    """The sentence `execute()` returns for each capability it can refuse on,
    not one chosen example -- `is_capability_refusal` matches an exact set, and
    a sentence added to the gate but not to that set would slip through here."""
    import assistant.actions as actions

    assert _main()._dispatch_outcome(actions._refuse(capability)) == "refused"


@pytest.mark.parametrize("reply", [
    "The current time is 12:37 AM.",
    "I couldn't find a file called 'x' to read.",
    "",
    None,
])
def test_an_ordinary_reply_is_still_a_success(reply):
    """The permitted path. A helper that answered "refused" for everything
    would satisfy the test above and relabel every turn."""
    assert _main()._dispatch_outcome(reply) == "success"


def test_a_longer_sentence_that_mentions_a_permission_is_not_a_refusal():
    """Exact match, by design: a handler that *reports* a permission problem in
    its own words has not been refused by the gate."""
    reply = "Windows said that needs the execute permission, which I lack."
    assert _main()._dispatch_outcome(reply) == "success"


# ─── both dispatch sites use it, and a handler's own report still wins ───────

def _pipeline():
    tree = ast.parse((_ROOT / "assistant" / "main.py").read_text(
        encoding="utf-8"))
    fns = [n for n in ast.walk(tree)
           if isinstance(n, (ast.AsyncFunctionDef, ast.FunctionDef))
           and n.name == "_turn_pipeline"]
    assert len(fns) == 1, "the turn pipeline moved or was split"
    return fns[0]


def test_both_dispatch_sites_record_through_the_helper():
    pipeline = _pipeline()
    sites = [n for n in ast.walk(pipeline)
             if isinstance(n, ast.Assign)
             and ast.unparse(n.targets[0]) == "_tracker.action_outcome"
             and "_dispatch_outcome" in ast.unparse(n.value)]
    assert len(sites) == 2, (
        f"expected the planner and execute branches; found {len(sites)}")

    # Not inside the `execute_action` branches only by accident: neither may
    # still assign a bare "success" straight after dispatch.
    bare = [n for n in ast.walk(pipeline)
            if isinstance(n, ast.If)
            and "HANDLER_REPORTED" in ast.unparse(n.test)
            and any(isinstance(b, ast.Assign)
                    and ast.unparse(b.value) == "'success'" for b in n.body)]
    assert not bare, "a dispatch site still records success unconditionally"


def test_a_handlers_own_failure_is_not_overwritten_by_the_helper():
    """`HANDLER_REPORTED` guards the assignment, so a `mark_action_failure`
    that also happened to leave a refusal-shaped reply stays a failure."""
    pipeline = _pipeline()
    guarded = [n for n in ast.walk(pipeline)
               if isinstance(n, ast.If)
               and "HANDLER_REPORTED" in ast.unparse(n.test)
               and any("_dispatch_outcome" in ast.unparse(b) for b in n.body)]
    assert len(guarded) == 2


# ─── the Task ends cancelled, including the durable-refusal case ─────────────

def test_a_refused_task_is_cancelled(tmp_path):
    """`begin()` asks `capability_refusal`; dispatch can also ask
    `durable_capability_refusal`, which a raised device passes at creation and
    fails at dispatch. That turn has a Task and ends refused -- the case the
    first draft of the status table said could not happen."""
    import assistant.actions as actions
    from assistant.brain import task_store
    from assistant.storage.db import Database, _reset_for_testing

    db = Database(tmp_path / "t.db")
    task_store.init(db)
    try:
        actions.set_principal("device:phone")
        actions.set_grants(frozenset(Capability))
        actions.set_raise_context(actions.RaiseContext(
            issued=frozenset(), raisable=frozenset(), ceiling=frozenset()))

        # Live grants carry the capability, so creation passes...
        task = task_store.begin("manage_monitor", "studio")
        assert task is not None, "creation was refused; the premise changed"
        # ...and the durable gate, which dispatch asks next, says no.
        from assistant.core.intent_capabilities import REQUIRED_CAPABILITY
        required = REQUIRED_CAPABILITY["manage_monitor"]
        assert actions.durable_capability_refusal(required) is not None

        assert task_store.finish(task, "refused") == "cancelled"
        assert task_store.load(task.task_id).status.value == "cancelled"
    finally:
        actions.current_grants.set(None)
        actions.set_principal(None)
        actions.current_raise_context.set(None)
        task_store._repo = None
        _reset_for_testing()
