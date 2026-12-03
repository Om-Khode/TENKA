"""telemetry.py — Interaction event tracking facade.

Thin delegation layer over storage.repos.telemetry.TelemetryRepo.
Provides TurnTracker (per-turn context object) and ContextVar-based
LLM accumulation for zero-touch metadata collection.
"""

import json
import logging
import re
import time
from collections import Counter
from contextvars import ContextVar, Token
from datetime import datetime
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from .storage.repos.telemetry import TelemetryRepo

logger = logging.getLogger("telemetry")

_repo: Optional["TelemetryRepo"] = None


def init_telemetry_db() -> None:
    global _repo
    from .storage.db import get_db
    from .storage.repos.telemetry import TelemetryRepo

    db = get_db()
    if db is None:
        raise RuntimeError(
            "telemetry.init_telemetry_db() called before storage.db.init_db(). "
            "Call init_db() first."
        )
    _repo = TelemetryRepo(db)
    logger.info("[TELEMETRY] Initialized")


def _get_repo() -> "TelemetryRepo":
    if _repo is None:
        init_telemetry_db()
    assert _repo is not None
    return _repo


# ─── ContextVar ─────────────────────────────────────────────────────────────

_current_tracker: ContextVar["TurnTracker | None"] = ContextVar(
    "current_turn_tracker", default=None
)


def set_current_tracker(tracker: "TurnTracker") -> Token:
    return _current_tracker.set(tracker)


def get_current_tracker() -> "TurnTracker | None":
    return _current_tracker.get()


def reset_current_tracker(token: Token) -> None:
    _current_tracker.reset(token)


# ─── Outcome marking ────────────────────────────────────────────────────────
#
# TENKA-v2 §17.P13. There was one channel here and it could say exactly one
# thing: `"failure"`. Everything else became `"success"`, because `main.py`
# assigns that after dispatch to any turn no handler contradicted.
#
# The vision agent is what made that a problem rather than a simplification. It
# already implements §11's uncertainty discipline internally -- when vision
# cannot confirm a TODO it marks it done-as-abandoned and the spoken reply says
# "(couldn't visually confirm: mobile, email)". So the sentence the user hears
# is honest and the row that gets stored says `success`, and
# `_maybe_mark_correction` reads the row.
#
# Precedence is **failure > uncertain > success**, and it is an ordering rather
# than a set of independent flags because two handlers in one turn can each know
# something different. Positive evidence against outranks no evidence either
# way -- `core/verdict.roll_up`'s argument, applied to the turn-level field
# instead of to a task's steps.

# The values `main.py` must not overwrite with "success" once a handler has set
# them. Exported so the assignment site reads the rule from here rather than
# repeating a literal, which is how `"uncertain"` would silently stop working
# the first time someone added a third value.
HANDLER_REPORTED = frozenset({"failure", "uncertain"})


def mark_action_failure(error_class: str, reason: str = "") -> None:
    """Mark the current turn as a failed action.

    Handlers that detect a non-recoverable failure (planner gave up,
    vision agent exhausted retries, browser verification failed) should
    call this so the telemetry outcome reflects reality rather than
    defaulting to "success" because the handler returned a graceful string.

    No-op when no tracker is set in the current context (e.g. background
    tasks). First failure wins — subsequent calls in the same turn keep
    the original error_class. A failure also overrides an earlier
    `mark_action_uncertain`: finding out it definitely did not work is
    strictly more information than not being able to tell.
    """
    tracker = _current_tracker.get()
    if tracker is None:
        return
    if tracker.action_outcome == "failure":
        return
    tracker.action_outcome = "failure"
    # Cap error_class to keep DB rows compact and avoid leaking huge payloads.
    cls = (error_class or "UnknownError")[:200]
    tracker.error_class = cls
    if reason:
        logger.debug(f"[TELEMETRY] action_failure: {cls}: {reason[:200]}")


def mark_action_uncertain(error_class: str, reason: str = "") -> None:
    """Mark the current turn as having produced an unconfirmable result.

    For a handler that did the work, believes it worked, and **could not
    verify it** -- the vision agent trusting an action signature after vision
    refused to confirm it three times. Not a failure: nothing says it did not
    work. Not a success either, and that distinction is the whole reason this
    exists rather than a second boolean.

    Does not overwrite a `"failure"` already set this turn, for the reason
    given above the module's precedence note. Idempotent: the first uncertain
    keeps its `error_class`, so the earliest thing that could not be confirmed
    is the one named in the row.
    """
    tracker = _current_tracker.get()
    if tracker is None:
        return
    if tracker.action_outcome in HANDLER_REPORTED:
        return
    tracker.action_outcome = "uncertain"
    cls = (error_class or "Unconfirmed")[:200]
    tracker.error_class = cls
    if reason:
        logger.info(f"[TELEMETRY] action_uncertain: {cls}: {reason[:200]}")


# ─── TurnTracker ────────────────────────────────────────────────────────────


# ─── Correction observers ────────────────────────────────────────────────────
#
# A turn the user immediately corrected is a signal other subsystems want --
# the manifest dispatcher demotes a selector after three of them. Telemetry
# publishes it and stays ignorant of the consumers, because the alternative is
# `telemetry -> automation`, which inverts the layering.
#
# Callbacks take the corrected turn's intent name. They must not raise; one is
# wrapped anyway, since a broken observer must not cost the correction record
# that has already been written.

_correction_observers: list = []


def register_correction_observer(callback) -> None:
    """Be told when a turn was corrected, and which intent it had.

    Idempotent by identity: registering the same callable twice is a no-op, so
    a re-init (personality switch, dispatcher rebuild) cannot double-count a
    correction into a demote-after-3 counter.
    """
    if callback not in _correction_observers:
        _correction_observers.append(callback)


def _notify_correction_observers(intent_name: str) -> None:
    for cb in list(_correction_observers):
        try:
            cb(intent_name)
        except Exception as e:  # noqa: BLE001 -- an observer is never load-bearing
            logger.debug(f"[TELEMETRY] correction observer failed: {e}")


class TurnTracker:
    """Per-turn context object that accumulates telemetry and writes on save()."""

    def __init__(self, session_id: str, input_modality: str, transcript: str) -> None:
        self.session_id = session_id
        self.input_modality = input_modality
        self.transcript = transcript
        self._start = time.monotonic()
        # Wall-clock anchor for cross-turn timing checks (e.g. the 30s
        # correction window). Captured at construction = right after STT
        # handed us the transcript, BEFORE the intent classifier runs.
        # Using datetime.now() at check time would unfairly penalise the
        # user when the classifier stalls on an LLM timeout. See F11b.
        self.utterance_wall_time: datetime = datetime.now()

        self.intent_detected: str | None = None
        self.intent_source: str | None = None
        self.action_dispatched: str | None = None
        self.action_outcome: str = "skipped"
        self.error_class: str | None = None
        # The turn's Task, when dispatch opened one (`brain/task_store.py`).
        # NULL on a turn that never dispatched -- honest, not always-null.
        self.task_id: str | None = None
        self.final_task_status: str | None = None

        # Capabilities a refusal named during this turn, wherever it happened.
        # Written by `actions._note_refusal`, read by the turn loop to decide
        # `security_skip` on the conversation row.
        #
        # A set, and mutated in place rather than reassigned, deliberately: a
        # refusal inside a planner step is six frames below the turn loop and
        # may be inside a task that copied the context, and mutating a shared
        # object is visible across a context copy where rebinding a contextvar
        # is not.
        #
        # Not persisted -- `telemetry_turns` has no column for it and the
        # question it answers is asked before the turn ends. Naming *which*
        # capability rather than a bare flag costs nothing and makes a debug
        # log say which grant was missing.
        self.refused_capabilities: set[str] = set()

        self.latency_stt_ms: int | None = None
        self.latency_intent_ms: int | None = None
        self.latency_action_ms: int | None = None
        self.latency_tts_ms: int | None = None
        self.latency_total_ms: int | None = None

        self.llm_calls_count: int = 0
        self.llm_tokens_in: int = 0
        self.llm_tokens_out: int = 0
        self.fallback_chain_depth: int = 0
        self.vision_calls_count: int = 0
        self.llm_providers_used: Counter = Counter()
        self.llm_models_used: Counter = Counter()

        # §15's O2, the three questions the store could not answer.
        #
        # `llm_purposes` is *why* each model call happened -- the `task_type`
        # every caller already chooses and `TASK_MODEL_MAP` already routes on,
        # which was never recorded. Without it the store could say a turn made
        # four model calls and not which were classification, which were
        # code-generation and which were the reply.
        #
        # `replan_count` and `recovery_count` are why planning and recovery
        # happened; a turn with three replans and one that ran straight through
        # look identical without them.
        #
        # `verification_tiers` is why she reported success -- which tier
        # decided, and how often it had to escalate. §11's whole argument is
        # that "it worked" depends on who checked.
        #
        # Counters rather than columns per key: a new task_type or a new
        # verification tier must not need a migration.
        self.llm_purposes: Counter = Counter()
        self.replan_count: int = 0
        self.recovery_count: int = 0
        self.verification_tiers: Counter = Counter()

        # §15's `context_bytes_by_profile`, and §12's O3. Summed rather than
        # replaced: a turn can build the same profile twice -- a planner that
        # replans builds `planning` again -- and the cost asked about is the
        # total.
        self.context_bytes: Counter = Counter()

    def note_context(self, profile: str, size_bytes: int) -> None:
        """Record what one built context bundle costs."""
        if profile and size_bytes:
            self.context_bytes[profile] += int(size_bytes)

    def note_replan(self) -> None:
        """A loop generated a fresh plan rather than continuing the old one."""
        self.replan_count += 1

    def note_recovery(self) -> None:
        """A recovery strategy was attempted after a step failed."""
        self.recovery_count += 1

    def note_verification(self, tier: str) -> None:
        """A verification tier reached a verdict. `tier` is
        `VerifyResult.tier` -- pre, code, vision, ambiguous or skipped."""
        if tier:
            self.verification_tiers[tier] += 1

    def record_llm_result(self, result) -> None:
        self.llm_calls_count += 1
        purpose = getattr(result, "task_type", None)
        if purpose:
            self.llm_purposes[purpose] += 1
        self.llm_tokens_in += result.tokens_in or 0
        self.llm_tokens_out += result.tokens_out or 0
        self.fallback_chain_depth = max(
            self.fallback_chain_depth, result.fallback_depth
        )
        # Provider/model are best-effort: streaming and some fallback paths
        # may pass "none" or empty. Skip those to avoid noise.
        provider = getattr(result, "provider", None)
        model = getattr(result, "model", None)
        if provider and provider != "none":
            self.llm_providers_used[provider] += 1
        if model and model != "none":
            self.llm_models_used[model] += 1

    def record_vision_call(self, result) -> None:
        self.vision_calls_count += 1
        self.record_llm_result(result)

    def save(self) -> None:
        self.latency_total_ms = int((time.monotonic() - self._start) * 1000)
        # JSON-encode counters; NULL when no calls happened so SQL queries can
        # filter on `IS NOT NULL` cleanly.
        providers_json = (
            json.dumps(dict(self.llm_providers_used))
            if self.llm_providers_used else None
        )
        models_json = (
            json.dumps(dict(self.llm_models_used))
            if self.llm_models_used else None
        )
        purposes_json = (
            json.dumps(dict(self.llm_purposes))
            if self.llm_purposes else None
        )
        tiers_json = (
            json.dumps(dict(self.verification_tiers))
            if self.verification_tiers else None
        )
        context_json = (
            json.dumps(dict(self.context_bytes))
            if self.context_bytes else None
        )
        try:
            _get_repo().create(
                session_id=self.session_id,
                timestamp=datetime.now().isoformat(),
                input_modality=self.input_modality,
                transcript=self.transcript,
                intent_detected=self.intent_detected,
                intent_source=self.intent_source,
                action_dispatched=self.action_dispatched,
                action_outcome=self.action_outcome,
                error_class=self.error_class,
                latency_total_ms=self.latency_total_ms,
                latency_stt_ms=self.latency_stt_ms,
                latency_intent_ms=self.latency_intent_ms,
                latency_action_ms=self.latency_action_ms,
                latency_tts_ms=self.latency_tts_ms,
                llm_calls_count=self.llm_calls_count,
                llm_tokens_in=self.llm_tokens_in,
                llm_tokens_out=self.llm_tokens_out,
                fallback_chain_depth=self.fallback_chain_depth,
                vision_calls_count=self.vision_calls_count,
                llm_providers_used=providers_json,
                llm_models_used=models_json,
                llm_purposes=purposes_json,
                replan_count=self.replan_count,
                recovery_count=self.recovery_count,
                verification_tiers=tiers_json,
                context_bytes_by_profile=context_json,
                task_id=self.task_id,
                final_task_status=self.final_task_status,
            )
        except Exception as e:
            logger.warning(f"[TELEMETRY] Failed to save event: {e}")


# ─── Correction Detection ───────────────────────────────────────────────────

# Explicit correction phrases at the start of a transcript. Generic across
# domains — no app names, no task-specific vocabulary. Case-insensitive.
# Each word/multi-word phrase here is anchored at the start so mid-sentence
# usage doesn't trigger ("I wrong-clicked the wrong button" doesn't match
# because "I" doesn't open the alternation).
_CORRECTION_PHRASE_RE = re.compile(
    r"^\s*("
    # Reversal / hesitation openers
    r"no|nope|wait|actually|i meant|i mean|stop|cancel|"
    r"never mind|nevermind|let me|hold on|"
    # Wrong-result phrases — F11a: 'wrong button' surfaced live as a
    # natural correction that wasn't caught.
    r"wrong|that's wrong|that is wrong|that was wrong|"
    # Negation / rejection
    r"not that|not it|that's not it|that isn't it|"
    # Selection-redirect phrases — common follow-up to ambiguous UI clicks.
    r"the other one|other one|something else|"
    # Undo intent
    r"undo|undo that"
    r")\b",
    re.IGNORECASE,
)


def _is_explicit_correction(transcript: str | None) -> bool:
    """True if transcript opens with a correction phrase."""
    if not transcript:
        return False
    return bool(_CORRECTION_PHRASE_RE.match(transcript))


def check_correction(tracker: TurnTracker) -> None:
    """Decide whether the current turn corrects the previous one.

    A correction requires BOTH:
      1. The previous turn happened within 30 seconds.
      2. There is an explicit signal that the user is retrying — either the
         previous turn outright failed/was skipped, OR the current transcript
         opens with a correction phrase (e.g. "no", "wait", "actually").

    `same_intent_repeated` is recorded independently: it fires whenever the
    same intent is detected within 30s, regardless of correction status.
    """
    try:
        repo = _get_repo()
        prev = repo.get_last_event(tracker.session_id)
        if not prev:
            return
        prev_time = datetime.fromisoformat(prev["timestamp"])
        # Measure from when the user finished speaking (tracker construction
        # = post-STT, pre-classifier), NOT from check time. Otherwise an
        # LLM stall during intent classification can blow the 30s window
        # even when the user spoke promptly. See F11b.
        elapsed_ms = (tracker.utterance_wall_time - prev_time).total_seconds() * 1000
        if elapsed_ms >= 30_000:
            return

        prev_outcome = (prev.get("action_outcome") or "").lower()
        prev_failed = prev_outcome in ("failure", "skipped")
        explicit = _is_explicit_correction(tracker.transcript)
        is_correction = prev_failed or explicit
        same_intent = tracker.intent_detected == prev["intent_detected"]

        # Always record same_intent_repeated when applicable; only flag
        # user_corrected when we have an actual correction signal.
        if is_correction or same_intent:
            repo.mark_correction(
                prev["id"],
                user_corrected=is_correction,
                same_intent=same_intent,
            )

        # ─── correction feedback, to whoever asked for it ────────────────────
        # This used to reach into `automation.manifest_runtime` directly to bump
        # a selector's failure counter. That is a domain module importing
        # automation -- backwards, and the only thing blocking a positive
        # `layers` contract that did not already have an exemption.
        #
        # Inverted: telemetry announces the correction and does not know who
        # cares. `automation/` -> `telemetry` is a legal downward edge, so the
        # dispatcher registers itself (see `manifest_runtime.init_dispatcher`).
        # A subsystem that wants this signal in future adds an observer instead
        # of adding an import here.
        if is_correction:
            _notify_correction_observers(prev.get("intent_detected") or "")
    except Exception as e:
        logger.debug(f"[TELEMETRY] Correction check failed (non-critical): {e}")
