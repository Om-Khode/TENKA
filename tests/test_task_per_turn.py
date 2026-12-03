"""A Task is opened at dispatch and closed with the turn.

`create_task` had no production caller for three phases, so `tasks` stayed empty
and `SUSPENDED_NEEDS_AUTHORITY` was a state nothing could reach.
`brain/task_store.py` is the caller. Its properties, in the order they matter:

1. **Creating a Task never decides anything.** It never refuses a turn dispatch
   would have permitted and never permits one dispatch would refuse. A Task that
   refused would be a third enforcement point beside the two in
   `.claude/rules/security.md`.
2. **The Task records the turn's own authority** -- `current_grants` and
   `current_principal` as installed, not a parameter.
3. **It is opened after the multi-step override**, so its intent is the one
   dispatch checks.
4. **The row and the Task agree** on how the turn ended.
5. **A5 still holds**: nothing `run_turn` reaches can build or resume a Task.

Run with:  py -3.11 -m pytest tests/test_task_per_turn.py -v
"""
import ast
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from assistant import config  # noqa: E402
from assistant.brain import task_store  # noqa: E402
from assistant.brain.task import TaskStatus  # noqa: E402
from assistant.core.capabilities import Capability  # noqa: E402

# What a tunnel ceiling carries: everything but EXECUTE and SYSTEM_CONTROL.
TUNNEL = frozenset({
    Capability.OBSERVE, Capability.RECALL, Capability.CHAT_SEND,
    Capability.SCREEN, Capability.FILES,
})
EVERYTHING = frozenset(Capability)


@pytest.fixture()
def db(tmp_path):
    from assistant.storage.db import Database, _reset_for_testing
    database = Database(tmp_path / "t.db")
    yield database
    _reset_for_testing()


@pytest.fixture()
def store(db):
    """The task store over a real SQLite file, reset afterwards."""
    task_store.init(db)
    yield task_store
    task_store._repo = None


@pytest.fixture()
def turn():
    import assistant.actions as actions

    def _install(grants, principal="device:phone"):
        actions.set_principal(principal)
        if grants is None:
            actions.current_grants.set(None)
        else:
            actions.set_grants(grants)

    yield _install
    actions.current_grants.set(None)
    actions.set_principal(None)


def _rows(db):
    return db.fetchall("SELECT * FROM tasks")


# ─── 1. creation never decides ───────────────────────────────────────────────

def test_a_permitted_turn_gets_a_running_task_and_a_row(store, db, turn):
    """The permitted path, stated first: a store that returned `None` always
    would satisfy every refusal test below and ship a feature that never
    creates a Task."""
    turn(EVERYTHING, principal="local")
    task = store.begin("get_time", "console")

    assert task is not None
    assert task.status is TaskStatus.RUNNING
    rows = _rows(db)
    assert [r["task_id"] for r in rows] == [task.task_id]
    assert rows[0]["status"] == "running"
    assert rows[0]["source"] == "console"


def test_a_refused_intent_returns_none_and_raises_nothing(store, db, turn):
    """A2 raises `PermissionError`; the store must swallow it. Letting it
    propagate turns Task creation into a refusal of its own."""
    turn(TUNNEL)
    required = config_required("computer_task")
    assert required not in TUNNEL, "pick an intent the tunnel cannot run"

    assert store.begin("computer_task", "studio") is None
    assert _rows(db) == [], "a refused turn banked a Task"


def test_unset_authority_returns_none_and_raises_nothing(store, db, turn):
    turn(None)
    assert store.begin("get_time", "console") is None
    turn(EVERYTHING, principal=None)
    assert store.begin("get_time", "console") is None
    assert _rows(db) == []


def config_required(intent):
    from assistant.core.intent_capabilities import (
        DEFAULT_REQUIRED, REQUIRED_CAPABILITY,
    )
    return REQUIRED_CAPABILITY.get(intent, DEFAULT_REQUIRED)


@pytest.mark.parametrize("grants", [TUNNEL, EVERYTHING, frozenset()],
                         ids=["tunnel", "everything", "nothing"])
def test_creation_agrees_with_dispatch_for_every_intent(store, turn, grants):
    """The property itself, over the whole intent table rather than a chosen
    example: a Task exists exactly when `capability_refusal` -- the predicate
    `execute()` calls -- would say yes.

    Neither direction may differ. A Task refused where dispatch permits is a
    new refusal; a Task created where dispatch refuses would be banked work the
    turn could not run."""
    import assistant.actions as actions

    turn(grants)
    intents = sorted(set(config.INTENTS)) + ["planner", "not_a_listed_intent"]
    assert len(intents) > 30, "walked almost nothing"

    for intent in intents:
        dispatch_refuses = actions.capability_refusal(
            config_required(intent)) is not None
        created = store.begin(intent, "console") is not None
        assert created != dispatch_refuses, (
            f"{intent!r} under {sorted(c.value for c in grants)}: dispatch "
            f"{'refuses' if dispatch_refuses else 'permits'} but a Task was "
            f"{'created' if created else 'not created'}")


# ─── 2. the Task records the turn's authority ────────────────────────────────

def test_the_task_records_the_installed_authority(store, db, turn):
    """`granted` and `principal` on the persisted row equal what the turn
    installed -- not the device's vault grants, not the transport ceiling."""
    turn(TUNNEL, principal="device:phone")
    task = store.begin("get_time", "studio")
    assert task is not None

    loaded = store.load(task.task_id)
    assert loaded.principal == "device:phone"
    assert loaded.granted == TUNNEL


def test_no_parameters_are_persisted(store, turn):
    """The user's raw words are not written to a table with no redaction."""
    turn(EVERYTHING, principal="local")
    task = store.begin("get_time", "console")
    assert store.load(task.task_id).parameters == {}


# ─── 3. opened after the override ────────────────────────────────────────────

def _pipeline():
    tree = ast.parse((_ROOT / "assistant" / "main.py").read_text(
        encoding="utf-8"))
    fns = [n for n in ast.walk(tree)
           if isinstance(n, (ast.AsyncFunctionDef, ast.FunctionDef))
           and n.name == "_turn_pipeline"]
    assert len(fns) == 1, "the turn pipeline moved or was split"
    return fns[0]


def _calls(node, attr):
    return [n for n in ast.walk(node)
            if isinstance(n, ast.Call)
            and getattr(n.func, "attr", None) == attr
            and getattr(getattr(n.func, "value", None), "id", None)
            == "_task_store"]


def test_a_task_is_opened_only_after_the_planner_override():
    """The intent is not final until `main.py` has run the multi-step override.
    A Task opened earlier records one intent while dispatch checks another, so
    A2 would be asking the wrong capability."""
    pipeline = _pipeline()
    begins = _calls(pipeline, "begin")
    assert len(begins) == 2, (
        "expected one begin() per dispatch site (planner and execute); found "
        f"{len(begins)}")

    override = [n.lineno for n in ast.walk(pipeline)
                if isinstance(n, ast.Assign)
                and any(ast.unparse(t) == "intent_result.intent"
                        for t in n.targets)
                and ast.unparse(n.value) == "'planner'"]
    assert override, "walked nothing: the planner override moved"
    for call in begins:
        assert call.lineno > max(override), (
            f"begin() at line {call.lineno} runs before the planner override "
            f"at {max(override)}")


def test_the_task_is_closed_in_the_turns_finally():
    """On every exit path, including the exception one -- a Task left RUNNING
    after its turn ended reads as work in flight."""
    pipeline = _pipeline()
    finals = [f for t in ast.walk(pipeline) if isinstance(t, ast.Try)
              for f in t.finalbody]
    closers = [c for f in finals for c in _calls(f, "finish")]
    assert len(closers) == 1, "finish() must be called once, in the finally"


def test_nothing_before_dispatch_opens_a_task():
    """Small talk, slash commands, teaching and policy refusals are not
    dispatches. They get no Task because `begin` is not reachable from them,
    not because a list excludes them."""
    pipeline = _pipeline()
    policy = [n.lineno for n in ast.walk(pipeline)
              if isinstance(n, ast.Call)
              and getattr(n.func, "id", None) == "evaluate_policy"]
    assert policy, "walked nothing: the policy check moved"
    for call in _calls(pipeline, "begin"):
        assert call.lineno > max(policy)


# ─── 4. the row and the Task agree ───────────────────────────────────────────

@pytest.mark.parametrize("outcome,status", [
    ("success", "succeeded"),
    ("failure", "failed"),
    ("uncertain", "uncertain"),
    ("skipped", "cancelled"),
])
def test_finish_maps_the_outcome_and_persists_it(store, db, turn, outcome,
                                                  status):
    turn(EVERYTHING, principal="local")
    task = store.begin("get_time", "console")

    assert store.finish(task, outcome) == status
    assert store.load(task.task_id).status.value == status


def test_an_unmapped_outcome_is_recorded_uncertain_not_guessed(store, turn):
    turn(EVERYTHING, principal="local")
    task = store.begin("get_time", "console")
    assert store.finish(task, "something_new") == "uncertain"


def test_finishing_nothing_is_nothing(store):
    assert store.finish(None, "success") is None


def test_the_telemetry_row_carries_the_tasks_id_and_final_status(
        store, db, turn, monkeypatch):
    """Through a real tracker, a real repo and a real file -- the first write
    to the V25 columns. Compared against the *persisted Task*, so a row that
    said one thing while the Task said another would fail."""
    from assistant import telemetry
    from assistant.storage.repos.telemetry import TelemetryRepo

    monkeypatch.setattr(telemetry, "_repo", TelemetryRepo(db))
    turn(EVERYTHING, principal="local")

    tracker = telemetry.TurnTracker(
        session_id="s", input_modality="text", transcript="what time is it")
    task = store.begin("get_time", "console")
    tracker.task_id = task.task_id
    tracker.action_outcome = "failure"
    tracker.final_task_status = store.finish(task, tracker.action_outcome)
    tracker.save()

    row = db.fetchone("SELECT task_id, final_task_status FROM "
                      "interaction_events WHERE session_id = 's'")
    assert row["task_id"] == task.task_id
    assert row["final_task_status"] == "failed"
    assert row["final_task_status"] == store.load(task.task_id).status.value


def test_a_turn_with_no_task_leaves_the_columns_null(db, monkeypatch):
    from assistant import telemetry
    from assistant.storage.repos.telemetry import TelemetryRepo

    monkeypatch.setattr(telemetry, "_repo", TelemetryRepo(db))
    tracker = telemetry.TurnTracker(
        session_id="s2", input_modality="text", transcript="hi")
    tracker.save()
    row = db.fetchone("SELECT task_id, final_task_status FROM "
                      "interaction_events WHERE session_id = 's2'")
    assert row["task_id"] is None and row["final_task_status"] is None


# ─── 5. A5 still holds ───────────────────────────────────────────────────────

def test_the_store_is_on_a5s_forbidden_list():
    """The line that makes the A5 test cover this module at all. Removing it
    lets `brain/turn.py` import the store and hand every background runner a
    path to Task construction, with the A5 test still green."""
    src = (_ROOT / "tests" / "test_brain_authority.py").read_text(
        encoding="utf-8")
    assert '"task_store"' in src.split("_FORBIDDEN =", 1)[1].split("\n", 1)[0]
