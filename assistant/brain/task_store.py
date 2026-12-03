"""A Task's life inside one turn: opened at dispatch, closed in the turn's `finally`.

`brain/authority.py:create_task` and `storage/repos/task.py` existed for three
phases with nothing calling them. This is the caller, and it is deliberately
small: `begin()` and `finish()`, plus the persistence facade the repo never had
a production constructor for (`telemetry.py` is the shape copied).

**Reachable from `main.py` only.** Not from `brain/turn.py`, and not from
anything the scheduler or the event bus imports. `scheduler.py` and
`automation/event_bus.py` import `run_turn` and install `LOCAL_GRANTS` on the
argument that whoever installed the trigger held `EXECUTE`; a path from
`run_turn` to Task construction would let a background runner bank or resume
work with full local privilege. `tests/test_brain_authority.py` lists this
module in `_FORBIDDEN`, and its AST half is what catches the transitive path --
a grep of the two runners' own source would not.

**Creating a Task never decides anything.** `begin()` returns `None` rather than
raising when `create_task` refuses (A2) or finds no authority installed (A1).
`actions.execute()` refuses one statement later with the same sentence, so the
turn is refused exactly as it would have been and a turn dispatch would permit
is never stopped here. Raising would add a third enforcement point beside the
two in `.claude/rules/security.md`, one that re-derives a decision the
predicate already owns. The property, stated once so a test can pin it:

    creating a Task never refuses a turn dispatch would have permitted, and
    never permits one dispatch would refuse.

**Why dispatch, not intent detection.** The intent is not final until
`main.py` has run the multi-step override, and a Task created earlier records
the pre-override intent -- so A2 checks one intent's capability while dispatch
checks another's. Opened at the two dispatch sites, the pre-dispatch branches
(slash commands, teaching, the recording guard, policy refusals, small talk)
never get a Task, by construction rather than by a list of exclusions.

`parameters` are not persisted. They carry the user's raw words, and a durable
table with no redaction is the wrong place for them.
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING, Optional

from .task import AuthorityMissing, Task, TaskStatus

if TYPE_CHECKING:
    from ..storage.repos.task import TaskRepo

logger = logging.getLogger("task_store")

_repo: Optional["TaskRepo"] = None


# ─── Telemetry outcome -> Task status ────────────────────────────────────────
#
# A dict, so a value added to the tracker's vocabulary is a visible omission
# rather than a quiet default (the same argument as `_PROC_OUTCOME_TO_TELEMETRY`
# in `main.py`).
#
# `"skipped"` -> `CANCELLED`, and the argument is worth having written down:
# it is the tracker's *default* and the value its three decline sites set
# (recording-mode drop, policy refusal, the KI-28 security skip). All of them
# mean the turn stopped without doing what was asked. `FAILED` would claim an
# attempt that did not happen and feed the correction detector a failure that
# was a decision. `CANCELLED` is legal from every non-terminal state and means
# "did not run to completion" without implying it tried.
#
# `"refused"` -> `CANCELLED` for the same reason, and it is present because the
# first draft of this table said it never occurs and was wrong. `begin()` asks
# the predicate `capability_refusal`; dispatch can also ask
# `durable_capability_refusal` for an intent in `PERSISTS_AUTHORITY`, which a
# raised device passes at creation and fails at dispatch. That turn has a Task
# and ends refused, and an unmapped value would have recorded it `UNCERTAIN`.
_OUTCOME_TO_STATUS: dict[str, TaskStatus] = {
    "success": TaskStatus.SUCCEEDED,
    "failure": TaskStatus.FAILED,
    "uncertain": TaskStatus.UNCERTAIN,
    "skipped": TaskStatus.CANCELLED,
    "refused": TaskStatus.CANCELLED,
}


def init(db=None) -> None:
    global _repo
    from ..storage.db import get_db
    from ..storage.repos.task import TaskRepo

    db = db or get_db()
    if db is None:
        raise RuntimeError(
            "task_store.init() called before storage.db.init_db(). "
            "Call init_db() first."
        )
    _repo = TaskRepo(db)


def _get_repo() -> "TaskRepo":
    if _repo is None:
        init()
    assert _repo is not None
    return _repo


def save(task: Task) -> None:
    _get_repo().save(task)


def load(task_id: str) -> Task | None:
    return _get_repo().load(task_id)


# ─── The turn's Task ─────────────────────────────────────────────────────────

def begin(intent: str, source: str) -> Task | None:
    """Create the turn's Task and mark it running, or return `None`.

    `None` is never a refusal. See the module docstring: whatever stopped the
    Task from being created will stop the dispatch that follows, with the same
    sentence, one statement later.

    Persisted once, already `RUNNING`: a crash between here and `finish()`
    leaves an honest row, which is the only reason to write before the work.
    """
    from .authority import create_task

    try:
        task = create_task(
            intent=intent, source=source,
            created_at=datetime.now().isoformat(),
        )
    except (PermissionError, AuthorityMissing) as e:
        logger.info("[TASK] none created for %r: %s", intent, e)
        return None
    except Exception as e:  # noqa: BLE001 -- observability never fails a turn
        logger.warning("[TASK] creation failed for %r: %s", intent, e)
        return None

    try:
        task = task.with_status(TaskStatus.RUNNING)
        save(task)
    except Exception as e:  # noqa: BLE001
        logger.warning("[TASK] could not persist %s: %s", task.task_id, e)
    return task


def finish(task: Task | None, outcome: str) -> str | None:
    """Move the Task to the status `outcome` implies and persist it.

    Returns the final status value for the telemetry row, or `None` when the
    turn had no Task. Never raises: this runs in the turn's `finally`, where an
    exception would mask whatever the turn was already reporting.

    An outcome outside the table becomes `UNCERTAIN`, not a guess in either
    direction. Not terminal -- `UNCERTAIN` and `NEEDS_CLARIFICATION` are
    deliberately absent from `task._TERMINAL`, and a turn can legitimately end
    with a non-terminal Task.
    """
    if task is None:
        return None

    target = _OUTCOME_TO_STATUS.get(outcome)
    if target is None:
        logger.warning("[TASK] unmapped outcome %r for %s; recording uncertain",
                       outcome, task.task_id)
        target = TaskStatus.UNCERTAIN

    try:
        task = task.with_status(target)
        save(task)
    except Exception as e:  # noqa: BLE001
        logger.warning("[TASK] could not finish %s: %s", task.task_id, e)
        return None
    return task.status.value
