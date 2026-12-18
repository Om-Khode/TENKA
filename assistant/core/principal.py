"""Who is driving the turn in flight.

`core/capabilities.py` answers *what* a caller may do. This answers *who* the
caller is, and they are genuinely different questions: 6a.5 asked only the
first, and that is precisely why a paired device legitimately holding `FILES`
could answer a file confirmation the person at the keyboard had armed. The
device was allowed to delete files. It just was not the one that had been
asked. See KI-13.

Lives in `core/` rather than beside `current_grants` in `actions/__init__.py`
for one structural reason: `pending.py` has to read it at arm time, and domain
code importing `actions/` would invert the layering the whole tree is built on.
`actions/__init__.py` re-exports all three names, so the two contextvars still
read as the pair they are at every call site that installs them.
"""
from __future__ import annotations

import contextlib
import contextvars
from typing import Iterator

current_principal: contextvars.ContextVar["str | None"] = \
    contextvars.ContextVar("tenka_current_principal", default=None)
"""Who the caller driving this turn *is*.

A contextvar rather than a parameter for exactly the reason `current_grants`
is one: `execute()` re-enters itself through `planner/executor.py`, pending
states are armed several frames below the turn that authorised them, and
threading an identity through every handler signature would mean every future
arming site is one forgotten argument away from arming a confirmation that
belongs to nobody. A contextvar is inherited by nested tasks automatically.

**The default is `None`, and `None` owns nothing.** Not "any owner" and not
"the local one" -- the absence of a decision is not a decision to allow, the
same way an unset `current_grants` refuses rather than permits. A turn that
reaches a pending answer site without anyone setting this cannot answer
anything, and that is the safe behaviour for that bug.
"""

LOCAL_PRINCIPAL: str = "local"
"""The identity of a caller physically at this machine.

Voice, the console, and the background automation runners (the scheduler and
the event bus) all state it explicitly, the same way they state `LOCAL_GRANTS`.
Device principals are spelled `f"device:{device_id}"` at the route that knows
which device authenticated, so the two namespaces cannot collide and no device
can name itself `"local"` -- the string is built from a prefix this side owns,
never from anything a caller sends.

It is never what an unset contextvar falls back to; see `current_principal`.
"""


def set_principal(principal: "str | None") -> "contextvars.Token":
    """Declare who the turn about to run *is*. Reset the token when it ends.

    Deliberately a plain setter with no default, matching `set_grants`: every
    call site has to name a principal, so "which caller is this?" is answered
    once, visibly, at the place that knows. `None` is a legal argument and
    means "nobody said" -- it owns nothing, which is the fail-closed answer.
    """
    return current_principal.set(principal)


# ─── Is the person at this machine asking for this, now? ──────────────────

live_turn: contextvars.ContextVar[bool] = \
    contextvars.ContextVar("tenka_live_turn", default=False)
"""True only while the one dispatch a person at this machine asked for, in a
live turn, is being decided.

Grants and principal cannot answer this. The scheduler and the event bus run
with `LOCAL_GRANTS` and `LOCAL_PRINCIPAL` on purpose, and a planner step or a
taught procedure runs inside the very turn that holds them. Some intents are
for the person at the keyboard only (`core.intent_capabilities.LIVE_TURN_ONLY`),
and the question they need answered is not *who* or *what* but *was this asked
for, just now, by someone here*.

**Default `False`, and `False` refuses.** The same fail-closed rule as
`current_principal`: a path nobody thought about is a path that never set it.

**Set for one dispatch, not for the turn.** `main.py` sets it with
`live_dispatch()` around exactly one `execute_action(...)` call, and
`actions.execute()` reads it and sets it `False` before its first `await`. So
the value `True` exists only between those two lines, where nothing can be
scheduled, and every task, thread or nested dispatch started from a handler
copies `False`. A turn-wide `True` would be copied into whatever the turn
spawned -- a context is copied when a task is created, and resetting it in the
parent does not reach the copy -- and a task that ran later would still read
`True`.
"""


@contextlib.contextmanager
def live_dispatch(at_this_machine: bool) -> Iterator[None]:
    """Mark the dispatch inside as asked for by the person at this machine.

    `at_this_machine` is stated by the caller, which is the only place that
    knows where the turn came from. Anything but `True` itself installs `False`.
    """
    token = live_turn.set(at_this_machine is True)
    try:
        yield
    finally:
        live_turn.reset(token)


@contextlib.contextmanager
def not_live() -> Iterator[None]:
    """Run the body as a dispatch nobody at the keyboard asked for.

    For the places that run steps the person did not name one by one: a plan,
    a taught procedure. Redundant with `actions.execute()` consuming the flag,
    on purpose -- each is a separate reason a step cannot read `True`.
    """
    token = live_turn.set(False)
    try:
        yield
    finally:
        live_turn.reset(token)


def installer_label() -> str:
    """Who to record as having installed something that will run later.

    `event_monitors`, `schedules`, `user_procedures` and `user_shortcuts` all
    store something that fires after the turn that created it, under grants
    the installer no longer has to be holding. Schema v21 records who asked.

    Read at the write boundary rather than threaded through every caller, for
    the reason `redact_secrets` is: a parameter is something a future caller
    forgets, and a forgotten one here writes a confident lie. The repos may
    read this because `storage/ -> core/` is a legal edge; `actions/` is not.

    **`None` becomes `"unknown"`, never `"local"`.** The column's migration
    default is `'local'`, which is honest for rows that predate it -- a remote
    device could not reach these intents at all before the raise mechanism
    existed. It is not honest for a new row whose principal nobody set, and a
    row that says `local` when nobody knows is worse than a row that says so.
    """
    return current_principal.get() or "unknown"
