"""
actions.py â€" Intent handlers (tools) for the Voice Assistant.

Mirrors the C# ToolRegistry.cs. Maps intent names to handler functions
and executes them with the extracted parameters.

Available tools:
  - create_note    : Save a text note to the sandbox directory
  - open_browser   : Open a URL in the default web browser
  - get_time       : Return the current date and time
  - get_weather    : Placeholder (offline, no API)
  - small_talk     : Return the LLM's conversational response
  - unknown        : Fallback handler
  - computer_task  : Run the agentic computer control loop
  - read_screen    : OCR the screen and summarize via LLM
  - find_and_click : Find text on screen and click it
  - code_executor  : Run LLM-generated Python code for system info / computations
  - memory_query   : Search past conversations and facts
"""

import logging

from .. import config

logger = logging.getLogger("actions")

from .registry import tool_registry
from .responses import personality_say
from .simple import (
    _sanitize_filename, handle_create_note, handle_open_browser,
    handle_get_time, handle_small_talk, handle_unknown,
    handle_set_reminder, handle_cancel_reminder,
    handle_hide_avatar, handle_show_avatar,
)
from .recording import (
    handle_start_recording, handle_stop_recording,
    handle_get_recording, handle_summarize_recording,
)
from .voice import handle_enroll_voice, handle_forget_voice
from .browser_extension_setup import handle_browser_extension_setup
from .browser_tabs import handle_browser_tabs
from .web_intelligence import handle_web_intelligence, handle_pending_web_snippet
from .camera import (
    handle_pending_camera_settings, handle_camera_look,
    handle_pending_forget_face, handle_meet_face,
    handle_recognize_face, handle_forget_face,
)
from .teaching import (
    start_teaching_session, start_batch_teaching,
    handle_pending_teaching, _parse_teaching_step,
    _step_description, _extract_slots_from_steps,
)
from .web import handle_web_search, handle_browse_url
from .memory_search import handle_memory_query, handle_store_memory
from .shortcuts import handle_manage_shortcut
from .procedures import handle_manage_procedure
from .schedule import handle_manage_schedule
from .monitors import handle_manage_monitor, handle_pending_monitor_disambig
from .file_ops import (
    handle_file_task,
    handle_pending_file_search, handle_pending_destructive,
)
from .pending_handlers import (
    handle_pending_device_auth, handle_pending_oauth_setup,
    handle_pending_messaging_disambig, handle_pending_messaging_send,
    handle_pending_incoming_message, handle_pending_knowledge_approval,
    handle_pending_egress_confirm,
    handle_pending_offer,
)
from .backup import handle_manage_backup
from .backup_pending import (
    handle_pending_backup_confirm_phrase, handle_pending_backup_oauth,
    handle_pending_backup_unlock_phrase, handle_pending_backup_restore_phrase,
)
from .da_handlers import (
    handle_computer_task, handle_read_screen, handle_find_and_click,
    handle_planner, handle_code_executor,
    handle_browser_action, handle_app_action,
)
from .manifest_dispatch import handle_manifest_dispatch  # noqa: F401  (registers via decorator)
from .self_knowledge import handle_self_knowledge  # noqa: F401  (registers via decorator)

# --- Pending states ---
# Each replaces a (_pending_X, _pending_X_ts, _X_TIMEOUT) triplet.
# The planner snapshots via pending_registry.snapshot().
# Adding a new pending state = register one more PendingState here.

from ..pending import PendingState, pending_registry

# `answers=` marks a genuine yes/confirm question: the notch draws it as a card
# whose buttons send exactly these words, which the handler already accepts
# from the keyboard. Every other question is answered by typing.
pending_file_search = pending_registry.register(PendingState("file_search", timeout=60.0))
pending_destructive = pending_registry.register(PendingState("destructive", timeout=60.0,
                                                answers=("confirm", "cancel")))
pending_camera_settings = pending_registry.register(PendingState("camera_settings", timeout=60.0,
                                                    answers=("yes", "no")))
pending_forget_face = pending_registry.register(PendingState("forget_face", timeout=30.0))
# Sensitive: its answers are an app's keys and an authorization code. Each step
# .touch()es, so the timeout is per step.
pending_oauth_setup = pending_registry.register(PendingState("oauth_setup", timeout=600.0,
                                                sensitive_input=True))
pending_device_auth = pending_registry.register(PendingState("device_auth", timeout=120.0))
pending_knowledge_approval = pending_registry.register(PendingState("knowledge_approval", timeout=60.0,
                                                       answers=("yes", "no")))
# KI-14. Armed by the planner's executor when a file chose the address a step
# is about to open. Short: nobody should return to an old question.
pending_egress_confirm = pending_registry.register(PendingState("egress_confirm", timeout=60.0,
                                                    answers=("yes", "no")))
pending_messaging_send = pending_registry.register(PendingState("messaging_send", timeout=60.0,
                                                   answers=("yes", "no")))
pending_messaging_disambig = pending_registry.register(PendingState("messaging_disambig", timeout=60.0))
pending_incoming_messages = pending_registry.register(PendingState("incoming_messages", timeout=30.0))
pending_monitor_disambig = pending_registry.register(PendingState("monitor_disambig", timeout=30.0))
teaching_session = pending_registry.register(PendingState("teaching_session", timeout=300.0))
pending_backup_confirm_phrase = pending_registry.register(PendingState("backup_confirm_phrase", timeout=180.0,
                                                          sensitive_input=True))
# 300s: the "I don't have an OAuth app yet" branch sends the user off to
# create one, enable the Drive API, and set a scope. Each step also
# .touch()es, so this is a per-step silence budget, not a total budget.
# Sensitive: its answers are a client secret and an authorization code.
pending_backup_oauth = pending_registry.register(PendingState("backup_oauth", timeout=300.0,
                                                 sensitive_input=True))
pending_backup_unlock_phrase = pending_registry.register(PendingState("backup_unlock_phrase", timeout=60.0,
                                                         sensitive_input=True))
pending_backup_restore_phrase = pending_registry.register(PendingState("backup_restore_phrase", timeout=60.0,
                                                         sensitive_input=True))
# An unsolicited proactive offer awaiting yes/no. The state's own timeout is a
# ceiling; the offer's TTL counts from when it was composed and is clamped to
# the same constant (core/offer.py).
from ..core.offer import OFFER_STATE_TIMEOUT_SECS as _OFFER_STATE_TIMEOUT_SECS
pending_offer = pending_registry.register(PendingState("proactive_offer",
                                          timeout=_OFFER_STATE_TIMEOUT_SECS,
                                          answers=("yes", "no")))
# Pieces of a watched page's files that are not public, or may hold a secret,
# waiting for the person's yes before a model sees them. Live-only: the yes
# must be said or typed here, now -- never sent from a device, a replay or
# anything else (`PendingState.live_only`). Holding page text, so short.
pending_web_snippet = pending_registry.register(PendingState("web_snippet", timeout=60.0,
                                                answers=("yes", "no"),
                                                live_only=True))

_destructive_disclosed: bool = False

# Background search result queue
import queue as _queue
_search_result_queue: _queue.Queue = _queue.Queue()


# ─── Capability grants for the turn in flight ────────────────────────────

import contextlib as _contextlib
import contextvars as _contextvars
import dataclasses as _dataclasses

from ..core.capabilities import Capability
from ..core.abort import UserAborted
from ..core.intent_capabilities import (
    DEFAULT_REQUIRED, LIVE_TURN_ONLY, PERSISTS_AUTHORITY, REQUIRED_CAPABILITY,
)

current_grants: _contextvars.ContextVar["frozenset[Capability] | None"] = \
    _contextvars.ContextVar("tenka_current_grants", default=None)
"""What the caller driving this turn is allowed to ask for.

A contextvar rather than a parameter for the same reason
`_telemetry.set_current_tracker` is one: `execute()` re-enters itself through
`planner/executor.py`, and threading a grant set through every handler
signature would mean every future handler is one forgotten argument away from
running unchecked. A contextvar is inherited by nested tasks automatically.

**The default is `None`, and `None` refuses.** Not "no restriction" -- the
absence of a decision is not a decision to allow. A turn that reaches dispatch
without anyone setting this is a bug, and the safe behaviour for that bug is
to do nothing.
"""

LOCAL_GRANTS: "frozenset[Capability]" = frozenset(Capability)
"""What a caller physically at this machine holds: everything.

Voice, the console, and the background automation runners (the scheduler and
the event bus) all set this explicitly. Setting it is a deliberate grant --
the person is at the keyboard, or the thing firing was installed by someone
who held EXECUTE at the time. It is never what an unset contextvar falls back
to; see `current_grants`.
"""


def set_grants(grants: "frozenset[Capability]") -> "_contextvars.Token":
    """Declare what the turn about to run may do. Reset the token when it ends.

    Deliberately a plain setter with no default: every call site has to name a
    grant set, so "which caller is this?" is answered once, visibly, at the
    place that knows.
    """
    return current_grants.set(grants)


# ─── Who the turn in flight is ───────────────────────────────────────────
# The other half of the pair above, and re-exported rather than defined here
# for one structural reason: `pending.py` reads `current_principal` at arm
# time, and domain code importing `actions/` would invert the layering. The
# definitions and the reasoning live in `core/principal.py`; these names exist
# so the two contextvars are installed side by side at every call site that
# installs them, which is the property `main.py`'s turn bracket depends on.
#
# `current_grants` answers what a caller may do. `current_principal` answers
# who it is. 6a.5 asked only the first, which is why a device legitimately
# holding FILES could answer a file confirmation the operator armed -- see
# KI-13, and `PendingState.owned_by`.

from ..core.principal import (  # noqa: F401  (re-exported by design)
    LOCAL_PRINCIPAL, current_principal, set_principal,
)
from ..core.principal import live_turn as _live_turn


# ─── What a raise could do for the turn in flight ────────────────────────
# `current_grants` alone cannot write an accurate refusal: it is already
# `effective(issued, ceiling, raised)`, the narrowed result, so by the time a
# capability is missing from it the narrowing that dropped it is gone. Two
# more facts distinguish the three refusals this codebase now needs to tell
# apart -- what the device was *issued*, and what this transport's `raisable`
# literal holds -- and neither lives on `current_grants`.
#
# Carried as a second contextvar, installed at the same call sites and reset
# in the same `finally` blocks as `current_grants`/`current_principal`, for
# the same reason those two are contextvars rather than parameters:
# `execute()` re-enters itself through `planner/executor.py`, and a turn's
# call sites are several frames removed from wherever `_refuse` eventually
# runs. See `core/principal.py` for the fuller version of this argument.
#
# It is a plain dataclass of two frozensets, not `io/api/policy.py`'s
# `ListenerPolicy` -- `io.api` may not be imported past this point in a
# turn's call graph for the AUTHENTICATE step to have already run, but more to
# the point, `_refuse` only ever needs two of that dataclass's seven fields.
# Reaching across the layer for a whole policy object to read two frozensets
# off it would be a needless coupling; the two frozensets travel instead,
# computed once where the policy is already in hand (`security.py`'s
# `authenticate()`, by way of `routes/chat.py`) and carried here as data,
# exactly as `CLAUDE.md`'s layering rule asks. It also lives beside
# `current_grants` rather than in `core/`, unlike `current_principal`: nothing
# in `core/` or `pending.py` needs to read it, so there is no layering reason
# to move it, and every reader of it already imports `actions/`.
@_dataclasses.dataclass(frozen=True)
class RaiseContext:
    """What this turn's caller was issued, what this transport carries for it
    without a raise, and what a raise could ever add.

    `issued` and `raisable` are the two facts `_refuse` needs beyond
    `current_grants` to tell "never issued" apart from "issued, raisable here"
    and from "issued, but this transport can never carry it".

    `ceiling` is the third, and it answers a different question:
    **what does this caller hold when no raise is in force?** That is
    `effective(issued, policy, raised=frozenset())`, i.e. `issued & ceiling` --
    the caller's *durable* authority. `current_grants` cannot answer it,
    because a raise has already been folded into that set and the narrowing
    that produced it is gone.

    The distinction is load-bearing. A raise is deliberately time-bounded, and
    a capability spent on installing a monitor, a schedule, a procedure or a
    shortcut is not: `automation/event_bus.py` and `scheduler.py` fire those
    later with `LOCAL_GRANTS`, on the stated argument that "whoever installed
    this already held EXECUTE". True -- for thirty minutes. Without the
    durable set there is no way to tell, at install time, whether the caller
    held the capability durably or only because a raise was live, so a
    half-hour raise could be converted into permanent local execution. See
    `durable_capability_refusal` below.
    """

    issued: "frozenset[Capability]"
    raisable: "frozenset[Capability]"
    # What this transport carries with no raise in force. Kept as the raw
    # ceiling rather than a pre-computed intersection so the arithmetic lives
    # in one place (`effective()`'s shape) and a reader can see both inputs.
    ceiling: "frozenset[Capability]"


current_raise_context: _contextvars.ContextVar["RaiseContext | None"] = \
    _contextvars.ContextVar("tenka_current_raise_context", default=None)
"""The pair `_refuse` reads to write an accurate sentence. `None` is the
fail-soft default -- a call site that installs `set_grants`/`set_principal`
but not this (because it predates this milestone, or a source nobody has
wired it for yet) must degrade to the old, always-correct-if-generic
sentence, never to a wrong one or a crash. See `_refuse` below.
"""

LOCAL_RAISE_CONTEXT = RaiseContext(issued=LOCAL_GRANTS, raisable=frozenset(),
                                   ceiling=LOCAL_GRANTS)
"""What a caller physically at this machine was issued and could ever raise:
everything, and therefore nothing left to raise. `_refuse` never actually
reaches the raisable/never-raisable branches for a local caller -- holding
`LOCAL_GRANTS` means `capability_refusal` never calls `_refuse` in the first
place -- so this exists for the same reason `LOCAL_GRANTS` itself is stated
explicitly rather than left unset: a caller that installs grants should
install its raise context the same way, not by omission.
"""


def set_raise_context(context: "RaiseContext | None") -> "_contextvars.Token":
    """Declare what a raise could reach for the turn about to run. Reset the
    token when it ends, matching `set_grants`/`set_principal`."""
    return current_raise_context.set(context)


def _refuse(required: Capability) -> str:
    """The refusal a caller sees when its grant set does not cover the intent.

    Names the capability -- the operator needs to know which one to grant --
    and nothing else. It must not leak what the intent would have done: a
    device that cannot reach `shutdown` should not learn that shutdown is a
    thing she can do. Under 120 chars with no paths and no error codes,
    because it may be spoken.

    Three sentences, not one, distinguished by `current_raise_context`
    (`None` degrades to the first, always-correct-if-generic sentence, the
    same one this function returned before Milestone 6b's live-test found it
    wrong for the other two cases):

    1. Never issued to this device, on any transport. The original sentence
       is exactly right here and stays byte-identical to it.
    2. Issued, narrowed away by this transport's ceiling, but within this
       transport's `raisable` -- a raise minted at the keyboard fixes it.
       Must say so.
    3. Issued, but this transport can never carry it, raised or not. Must
       not promise a raise that cannot happen.

    **What each sentence discloses, stated rather than waved away.** A
    device's own issued set and its own effective set are already readable
    off `GET /v1/session` (`grants`, `effective`, `raised`, `policy`), so
    case 1 and the "this device holds it" half of cases 2 and 3 tell a
    caller nothing new.

    Raisable-ness is different and the difference is worth being honest
    about: it is **not** on the session payload, and the one route that does
    publish it (`GET /v1/transports`) is `require_admin(SYSTEM_CONTROL)` --
    loopback only. So case 2 is the first thing in this API to tell a remote
    caller that a capability is raisable on its transport. Accepted as a
    stated trade-off, not an oversight, on two grounds: every `raisable` set
    is static data checked into a public repository, so it is not secret from
    anyone who can read TENKA at all; and minting a raise is
    `require_admin(SYSTEM_CONTROL)` on a loopback listener, so a remote
    caller learns something it has no route to act on. If either of those
    ever stops being true, this sentence is the thing to revisit.
    """
    context = current_raise_context.get()
    if context is None or required not in context.issued:
        return _REFUSAL_NOT_HELD.format(cap=required.value)
    if required in context.raisable:
        return _REFUSAL_RAISABLE.format(cap=required.value)
    return _REFUSAL_NEVER_CARRIED.format(cap=required.value)


# ─── Recognising a refusal we wrote ──────────────────────────────────────

_REFUSAL_NOT_HELD = (
    "That needs the {cap} permission, which this device doesn't have.")
_REFUSAL_RAISABLE = (
    "This device holds {cap}; raise it from the keyboard to use it here.")
_REFUSAL_NEVER_CARRIED = (
    "This device holds {cap}, but this connection can never carry it.")
_REFUSAL_NO_RAISE_CONTEXT = (
    "That needs the {cap} permission on this connection, and I can't confirm "
    "it here.")
_REFUSAL_NOT_DURABLE = (
    "A raised {cap} can't install something that keeps running after the "
    "raise ends. Do it from the keyboard.")
# No `{cap}`: holding a capability is not what is missing. `str.format`
# ignores the unused keyword, so it renders like the others.
_REFUSAL_NOT_LIVE = (
    "I only do that when you ask me yourself, at this computer.")

_REFUSAL_TEMPLATES: "tuple[str, ...]" = (
    _REFUSAL_NOT_HELD,
    _REFUSAL_RAISABLE,
    _REFUSAL_NEVER_CARRIED,
    _REFUSAL_NO_RAISE_CONTEXT,
    _REFUSAL_NOT_DURABLE,
    _REFUSAL_NOT_LIVE,
)
"""Every sentence this module returns to say no, as data.

Templates rather than f-strings inline, for one reason:
`is_capability_refusal` below has to recognise every one of them, and a second
hand-maintained copy would drift. Both predicates render from these names and
the recogniser matches against them, so there is one source and drift is not
expressible. `{cap}` is the only substitution; nothing else in a refusal
varies.

**Five, not three.** The first draft of this tuple held only the three
`_refuse` writes and missed the two `durable_capability_refusal` writes
directly -- so a durable refusal inside a planner step would have stayed
unrecognised and gone on being recorded as a success, which is the whole
defect this exists to close. Enumerating the sentences a boundary can produce
is the same discipline as enumerating the paths around it, and it failed the
same way the first time.

The wording has already moved once -- 6b's live test found the single original
sentence wrong for two of its three cases and split it into three -- so "the
wording is stable enough to copy elsewhere" is not an assumption this tree has
earned. `tests/test_refusal_is_a_failure.py` drives both predicates through
every reachable branch and asserts each result is recognised, so a sixth
sentence written inline reds a test instead of quietly escaping.
"""

_REFUSAL_SENTENCES: "frozenset[str]" = frozenset(
    template.format(cap=capability.value)
    for template in _REFUSAL_TEMPLATES
    for capability in Capability
)
"""Every string `_refuse` can return: three templates x seven capabilities.

Materialised once at import rather than matched by pattern. Twenty-one exact
strings cannot false-positive on a handler's own output the way
`"permission"` or a regex over the sentence shape could, and a user saying one
of these sentences verbatim is not a case worth designing for.
"""


def _note_refusal(required: Capability) -> None:
    """Record on the turn's tracker that a capability decision said no.

    **Why a ledger and not just the return value.** A refusal that happens at
    the top of a turn is visible to the turn loop, which sets
    `_security_skip_this_turn` and keeps the reply honest. A refusal that
    happens *inside* a planner step is not: `execute()` returns the sentence to
    `planner/executor.py`, six frames down, and the turn loop never learns it
    happened. The turn is then summarised into `session_snapshots` and replayed
    verbatim as fact next session -- which is the failure
    `session._exclude_security_skips` was written for, reached through a door
    it does not cover.

    The tracker is the right home rather than a new contextvar: it already
    exists per turn, `main.py` already installs and resets it around exactly
    the region that decides `security_skip`, and a set on it is mutable, so the
    note is visible to the turn loop even from a nested task that copied the
    context.

    Best-effort by construction. `get_current_tracker()` is `None` for the
    scheduler and the event bus, which install grants but no tracker -- and
    neither writes a `conversations` row, so there is nothing there for this to
    protect. It must never raise: a refusal is already the safe answer, and a
    bookkeeping failure must not turn one into an exception at a security
    boundary.
    """
    _note_refused(required.value)


def _note_refused(label: str) -> None:
    """`_note_refusal`'s ledger write, for a refusal that is not about a
    capability (`live_turn_refusal`)."""
    try:
        from .. import telemetry as _telemetry
        tracker = _telemetry.get_current_tracker()
        if tracker is not None:
            tracker.refused_capabilities.add(label)
    except Exception:      # pragma: no cover - bookkeeping is never fatal
        pass


def is_capability_refusal(text: "str | None") -> bool:
    """Did `_refuse` write this string?

    The question a caller needs when it is holding a result and has to decide
    whether the work happened. `execute()` returns the refusal as its entire
    return value, so an exact match is the right test and a substring match
    would be the wrong one -- a handler that legitimately *reports* a
    permission problem in a longer sentence has not been refused by this
    module and must not be treated as though it had.

    **Why this exists.** `planner/executor.py` records a step's result and asks
    `_step_failed()` whether it went wrong, and that predicate matches some
    sixty failure phrases and eleven prefixes -- none of which any refusal
    sentence contains. So a refused step was recorded `status="success"` with
    the refusal as its output: the plan continued, a dependent step got the
    refusal text as its `$step_N` input, and `_synthesize_result` composed the
    spoken answer out of steps marked successful. The gate held and the report
    about it lied, which is the shape this project has already paid for once
    (KI-28).

    Text-matching a security decision is not the design anyone would choose;
    the alternative -- a flag threaded back through `execute()`'s return --
    means changing what every handler returns. Single-sourcing the sentences is
    what makes the text-match safe, and
    `tests/test_refusal_is_a_failure.py` pins that `execute()` returns
    `_refuse`'s output unwrapped, so a future path that wraps it reds a test
    rather than silently stopping this from matching.
    """
    return bool(text) and text.strip() in _REFUSAL_SENTENCES


def capability_refusal(required: Capability) -> "str | None":
    """May the turn in flight do a thing that costs `required`?

    Returns `None` when it may, and the refusal sentence when it may not.

    **This is the only predicate in the tree that answers that question.**
    `execute()` below calls it, and so does every branch of
    `main.py:process_text_from_queue` that produces an effect and returns
    before dispatch, and so does `procedure_executor.run_procedure` as a
    backstop for the scheduler. That matters more than it looks: the 6a.5
    review found the gate guarding the last door while five earlier ones stood
    open, and the reason a second door could be built unguarded is that the
    check lived *inside* `execute()` rather than beside it as something a
    caller could ask. A separate re-implementation at each site would be the
    same mistake with more code.

    Fails closed twice over: an unset grant set (`None`) refuses everything --
    the absence of a decision is not a decision to allow -- and any caller that
    wants a capability the turn does not hold is refused rather than warned.

    Deliberately synchronous, and its only side effects are a log line and the
    turn-ledger note below -- so a branch can consult it in an `if` condition
    without restructuring itself.
    """
    granted = current_grants.get()
    if granted is not None and required in granted:
        return None
    logger.info(
        f"Refused: needs {required.value}, caller holds "
        f"{'nothing (grants unset)' if granted is None else sorted(c.value for c in granted)}"
    )
    _note_refusal(required)
    return _refuse(required)


def durable_capability_refusal(required: Capability) -> "str | None":
    """May the turn in flight do a thing that keeps working after it ends?

    Same shape as `capability_refusal`, different question. That one asks what
    the caller may do *now*, which includes anything a live raise has lifted.
    This one asks what the caller holds **durably** -- with no raise in force
    -- because an effect that outlives the turn outlives the raise too.

    The hole this closes: a raise is minted at the keyboard, scoped to one
    device and one transport, and expires. But `manage_monitor`,
    `manage_schedule`, `manage_procedure`, `manage_shortcut` and
    `manage_backup` all *install* something that runs later, and
    `automation/event_bus.py` and `scheduler.py` run it with `LOCAL_GRANTS` on
    the argument that "whoever installed this already held EXECUTE". That
    argument is sound only if "held" means durably. Spend a thirty-minute
    raise on installing a monitor and the expiry stops mattering: the row
    fires forever, attributed to `local`.

    So the answer comes from `issued & ceiling` -- exactly
    `effective(issued, policy, raised=frozenset())` -- never from
    `current_grants`, which already has the raise folded in.

    **`None` refuses here**, unlike in `_refuse` where an absent context
    degrades to a generic sentence. The two defaults differ because the
    questions differ: `_refuse` is choosing *wording* for a refusal that has
    already happened, so a missing context can only make the sentence vaguer.
    This is choosing whether to *permit* a durable effect, and a caller whose
    durable authority cannot be established has not established it. A local
    caller installs `LOCAL_RAISE_CONTEXT` explicitly, and so do the scheduler
    and the event bus, so `None` means a call site nobody has wired -- which
    is a bug, and doing nothing is the safe behaviour for it.

    Returns `None` when the caller may, and a sentence when it may not.
    """
    context = current_raise_context.get()
    if context is None:
        logger.info(
            f"Refused durable action needing {required.value}: no raise "
            f"context installed, so durable authority cannot be established"
        )
        _note_refusal(required)
        return _REFUSAL_NO_RAISE_CONTEXT.format(cap=required.value)

    durable = context.issued & context.ceiling
    if required in durable:
        return None

    # Held, but only because a raise is live. Say so plainly: the operator is
    # the one who minted it and needs to know why it did not carry.
    _live = current_grants.get() or frozenset()
    if required in _live:
        logger.info(
            f"Refused durable action needing {required.value}: held only "
            f"under a live raise, which would expire while the effect lasted"
        )
        _note_refusal(required)
        return _REFUSAL_NOT_DURABLE.format(cap=required.value)

    logger.info(
        f"Refused durable action needing {required.value}: not in the "
        f"caller's durable set"
    )
    _note_refusal(required)
    return _refuse(required)


def live_turn_refusal(intent: str, *, live: bool,
                      from_planner: bool) -> "str | None":
    """May this dispatch of `intent` run, given whether it was asked for live?

    A third question beside the two above. They ask what the caller holds;
    this asks whether the person at this machine asked for *this dispatch*, in
    a live turn. A scheduled run, a fired monitor, a plan step and a procedure
    hold `LOCAL_GRANTS` legitimately, so only `live_turn` tells them apart.

    `live` is the value `execute()` read off `core.principal.live_turn` before
    clearing it. `from_planner` refuses on its own: a step a plan chose is not
    one the person named, whatever the flag says. Two separate reasons, so
    that losing one does not open the door.

    Applies only to `core.intent_capabilities.LIVE_TURN_ONLY`. Returns `None`
    when the dispatch may run, else the refusal sentence.
    """
    if intent not in LIVE_TURN_ONLY:
        return None
    if live is True and not from_planner:
        return None
    logger.info(
        f"Refused '{intent}': not a live request from this machine "
        f"(live={live!r}, from_planner={from_planner!r})"
    )
    _note_refused("live_turn")
    return _REFUSAL_NOT_LIVE


# â"€â"€â"€ Preference-Aware Defaults â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€


def _apply_preference_defaults(intent: str, params: dict) -> dict:
    """
    Fill missing action parameters from user preferences.

    Checks active preferences and injects defaults when the user hasn't
    specified an app, platform, or other routing detail. Also enriches
    code_executor goals with preference hints.

    Adds '_pref_applied' key to params when a preference is used,
    so downstream code can track it for confidence feedback.

    Args:
        intent: The detected intent name.
        params: The current parameter dict from intent detection.

    Returns:
        The (potentially enriched) params dict.
    """
    try:
        from .. import preferences

        # â"€â"€ Goal enrichment for code_executor / planner â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€
        # These intents pass raw user speech as 'goal'. We append
        # preference hints so the code generator knows which apps to use.
        if intent in ("code_executor", "planner") and "goal" in params:
            hints = _build_goal_hints()
            if hints:
                params["_pref_hints"] = hints  # available for code_executor prompt

        # â"€â"€ Messaging platform defaults â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€
        # When user says "message Arjun" without specifying platform
        goal = params.get("goal", "").lower()
        from ..core.known_apps import get_apps_by_category as _get_msg_apps
        _messaging_keywords = {"message", "text", "send"} | frozenset(_get_msg_apps("messaging_default"))
        if intent == "code_executor" and any(
            kw in goal for kw in _messaging_keywords
        ):
            # Check contact-specific preference first
            # Try to extract a contact name from the goal
            contact = _extract_contact_from_goal(goal)
            if contact:
                contact_pref = preferences.get_preference(
                    f"contact_{contact}_app"
                )
                if contact_pref and contact_pref["confidence"] >= preferences.CONFIDENCE_SILENT:
                    params.setdefault("_pref_platform", contact_pref["value"])
                    params["_pref_applied"] = f"contact_{contact}_app"
                    return params

            # Fall back to general messaging preference
            general_pref = preferences.get_preference("messaging_default")
            if general_pref and general_pref["confidence"] >= preferences.CONFIDENCE_SILENT:
                params.setdefault("_pref_platform", general_pref["value"])
                params["_pref_applied"] = "messaging_default"

        # â"€â"€ Music app defaults â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€
        if intent == "code_executor" and any(
            kw in goal for kw in ("play", "music", "song", "playlist", "lo-fi", "lofi")
        ):
            music_pref = preferences.get_preference("music_app")
            if music_pref and music_pref["confidence"] >= preferences.CONFIDENCE_SILENT:
                params.setdefault("_pref_app", music_pref["value"])
                params["_pref_applied"] = "music_app"

        # â"€â"€ Environment defaults (project path, downloads, etc.) â"€â"€â"€â"€â"€
        if intent in ("file_task", "code_executor"):
            if "project" in goal:
                proj_pref = preferences.get_preference("project_path")
                if proj_pref and proj_pref["confidence"] >= preferences.CONFIDENCE_SILENT:
                    params.setdefault("_pref_path", proj_pref["value"])
                    params["_pref_applied"] = "project_path"
            elif "download" in goal:
                dl_pref = preferences.get_preference("downloads_folder")
                if dl_pref and dl_pref["confidence"] >= preferences.CONFIDENCE_SILENT:
                    params.setdefault("_pref_path", dl_pref["value"])
                    params["_pref_applied"] = "downloads_folder"

    except Exception as e:
        logger.debug(f"Preference defaults failed (non-fatal): {e}")

    return params


def _build_goal_hints() -> str:
    """
    Build a short hint string from active routing/environment preferences
    for injection into code_executor or planner prompts.

    Returns:
        A string like "User preferences: music_app=<app>, messaging_default=<app>"
        or empty string if no preferences qualify.
    """
    try:
        from .. import preferences
        from ..storage.repos.preference import USER_STATED_SOURCES

        prefs = preferences.get_active_preferences(
            min_confidence=preferences.CONFIDENCE_SILENT
        )
        # Provenance, not just confidence -- and this consumer is the strictest
        # in the tree for a reason that is about the destination, not the value.
        #
        # These pairs are appended to the `code_executor` and `planner`
        # prompts, so what a wrong one buys is generated code that runs in a
        # subprocess. `automation/router.py` reads preferences too and accepts
        # a model-proposed one at a lower floor, because the worst case there
        # is opening the wrong application. The blast radii are not comparable,
        # so the rules are not either.
        #
        # Confidence alone was the whole check, and it was reachable: a
        # reflection-written preference clamps to 0.4 on write, and
        # `bump_confidence` used to add +0.15 per re-proposal with nothing
        # verifying the count -- so three nights of the model agreeing with
        # itself reached CONFIDENCE_SILENT and entered this prompt. That path is
        # capped now (see `MODEL_PROPOSED_CEILING`), and this check is the other
        # half: even at confidence 1.0, a value no human stated does not go into
        # a code-generation prompt.
        #
        # A user-stated value needs no untrusted-content fence here, and that is
        # the point of filtering rather than fencing: after this line the value
        # is the user's own words, which is what the trusted position is for.
        routing = [
            p for p in prefs
            if p["category"] in ("app_routing", "contact_routing", "environment")
            and p.get("source") in USER_STATED_SOURCES
        ]
        if not routing:
            return ""

        pairs = [f"{p['key']}={p['value']}" for p in routing]
        return "User preferences: " + ", ".join(pairs)

    except Exception:
        return ""


def _extract_contact_from_goal(goal: str) -> str:
    """
    Try to extract a contact name from a messaging goal string.
    Very basic â€" looks for common patterns like 'message arjun', 'text mom',
    'send to john'. Returns lowercase name or empty string.
    """
    import re
    from ..core.known_apps import get_apps_by_category as _get_cat
    _msg_app_alt = '|'.join(re.escape(a) for a in _get_cat("messaging_default"))
    patterns = [
        r"(?:message|text|send\s+(?:a\s+)?(?:message\s+)?to)\s+(\w+)",
        rf"(?:{_msg_app_alt})\s+(?:to\s+)?(\w+)",
        r"(?:tell|ask)\s+(\w+)",
    ]
    for pattern in patterns:
        match = re.search(pattern, goal, re.IGNORECASE)
        if match:
            name = match.group(1).lower()
            # Filter out common non-name words
            if name not in ("me", "my", "the", "a", "an", "it", "that", "this"):
                return name
    return ""


async def execute(intent: str, params: dict, llm_response: str = "",
                  bridge=None, _from_planner: bool = False) -> str:
    """
    Execute the tool matching the given intent.

    Args:
        intent:        The intent name (e.g. "create_note").
        params:        Dictionary of parameters from the IntentResult.
        llm_response:  The LLM's conversational response (used for small_talk/unknown).
        bridge:        Optional UnityBridge instance (needed for computer_task).
        _from_planner: If True, skip multi-step re-routing in code_executor
                       to prevent plannerâ†’code_executorâ†’planner loops.

    Returns:
        A human-readable response string describing what happened.
    """
    # The live-turn flag is read once and cleared, before the first `await`,
    # so `True` reaches exactly this dispatch and nothing it starts: a nested
    # dispatch, a task or a thread made by the handler sees `False`
    # (`core/principal.py:live_turn`). Not restored: the caller's
    # `live_dispatch()` resets it to what it was before the window anyway.
    _live = _live_turn.get()
    _live_turn.set(False)

    if intent == "read_file":
        intent = "file_task"

    # ── The capability gate ──────────────────────────────────────────────
    # This is the only site in the tree that resolves a handler, and
    # planner/executor.py re-enters through it, so a planned step is checked
    # by the same rule as a direct turn, recursively -- without the planner
    # knowing the rule exists.
    #
    # Placed above _apply_preference_defaults deliberately: a refused intent
    # must not first read the preference store and mutate its params. The
    # refusal costs one dict lookup and touches nothing.
    #
    # An unclassified intent requires EXECUTE, and an unset grant set refuses
    # everything. Both are the fail-closed direction; see
    # core/intent_capabilities.py and `current_grants`.
    _required = REQUIRED_CAPABILITY.get(intent, DEFAULT_REQUIRED)
    _refusal = capability_refusal(_required)
    if _refusal is not None:
        logger.info(f"Refused intent '{intent}'")
        return _refusal

    # ── The durability gate ──────────────────────────────────────────────
    # Immediately after the capability gate and before anything else, at the
    # same choke point and for the same reason: this is the only site that
    # resolves a handler, so a planned step re-entering through here is
    # checked by the same rule as a direct turn.
    #
    # An intent that installs something which runs later must be paid for out
    # of the caller's *durable* authority, not out of a live raise. A raise
    # expires; a monitor does not. See `durable_capability_refusal` and
    # `core/intent_capabilities.PERSISTS_AUTHORITY`.
    #
    # Membership, not a default: the two sets are exhaustive over
    # `config.INTENTS` and a test fails on any intent in neither. An intent
    # missing from both reaches this line, is not in `PERSISTS_AUTHORITY`, and
    # is therefore treated as transient -- so the test is what closes that
    # direction, not this branch.
    if intent in PERSISTS_AUTHORITY:
        _durable_refusal = durable_capability_refusal(_required)
        if _durable_refusal is not None:
            logger.info(
                f"Refused intent '{intent}': installs something that outlives "
                f"the turn, and {_required.value} is not held durably"
            )
            return _durable_refusal

    # ── The live-turn gate ───────────────────────────────────────────────
    # Third, at the same choke point: some intents are for the person at the
    # keyboard asking now, and a full grant set does not say that. See
    # `live_turn_refusal` and `core/intent_capabilities.LIVE_TURN_ONLY`.
    _live_refusal = live_turn_refusal(intent, live=_live,
                                      from_planner=_from_planner)
    if _live_refusal is not None:
        return _live_refusal

    # Apply preference defaults before routing
    params = _apply_preference_defaults(intent, params)

    # Look up the handler; fall back to handle_unknown
    handler = tool_registry.get(intent) or handle_unknown

    # The notch accepts nothing but Stop while a handler may be driving the
    # desktop. Which handlers may is read off the capability table, not kept
    # as a list: an intent that needs EXECUTE -- and every intent nobody
    # classified, which defaults to EXECUTE -- holds the lock; one that needs
    # less (small talk, the time, a note) does not. Taken only after both
    # gates have passed, so a refused intent touches nothing. Every dispatch
    # passes here -- a direct turn, a planner step, a scheduled search, a
    # fired monitor, the internal browser/app targets -- and it nests.
    from ..io.ui_bus import ui_bus as _ui_bus
    with (_ui_bus.acting() if _required is Capability.EXECUTE
          else _contextlib.nullcontext()):
        try:
            # Check if the handler is async (new handlers)
            import asyncio
            if asyncio.iscoroutinefunction(handler):
                # Pass _from_planner to code_executor if it accepts it
                import inspect
                sig = inspect.signature(handler)
                if '_from_planner' in sig.parameters:
                    result = await handler(params, llm_response, bridge,
                                           _from_planner=_from_planner)
                else:
                    result = await handler(params, llm_response, bridge)
            else:
                result = handler(params, llm_response)
            from ..core.private_output import loggable_reply
            logger.info(f"Executed '{intent}': {loggable_reply(result)}")

            # Track successful preference application
            # If a preference was applied and the handler completed without
            # the user correcting it, record the successful use.
            _pref_key = params.get("_pref_applied")
            if _pref_key:
                try:
                    from .. import preferences
                    preferences.record_preference_used(_pref_key)
                    logger.debug(f"Preference '{_pref_key}' applied successfully")
                except Exception:
                    pass

            return result
        except Exception as e:
            # A plan step's abort goes up to whoever runs the plan.
            if _from_planner and isinstance(e, UserAborted):
                raise
            logger.error(f"Error executing '{intent}': {e}")
            return f"Sorry, I encountered an error: {e}"


