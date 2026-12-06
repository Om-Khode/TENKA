"""
Proactive offers: the value type, the replay marker, and the gating ledger.

Pure stdlib. An Offer is a short, answerable suggestion; the ledger decides
whether one may be composed or delivered (daily budget, per-kind backoff,
duplicate cooldown). Nothing here knows about any specific app or kind.
"""

import re
import threading
import time
from dataclasses import dataclass
from datetime import date
from typing import Callable, Iterable

# ─── Constants ────────────────────────────────────────────────────────────────

# Caps sized to the notch card, which elides after ~250 characters and cuts
# the tail: the whole `offer_prompt` line (template + both) must always fit.
MAX_ACTION_CHARS = 120
MAX_NUDGE_CHARS = 100
BACKOFF_BASE_SECS = 6 * 3600.0
BACKOFF_CAP_SECS = 48 * 3600.0
SEEN_COOLDOWN_SECS = 6 * 3600.0
# How long an offer's yes/no question stays open: the pending state's timeout,
# and the ceiling on any offer's TTL, so "yes" can never arrive for an offer
# the question has outlived or the other way round. One number, two readers
# (`actions.pending_offer` and the analyzer).
OFFER_STATE_TIMEOUT_SECS = 120.0
# Marks a stored turn that replayed an accepted offer's action: the words are
# the model's, not the user's, and nothing may learn from them as user voice.
REPLAY_MARKER = "[accepted offer]"


# ─── Types ────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Offer:
    kind: str
    text: str
    action_text: str
    context_app: str
    composed_at: float
    ttl_secs: float


@dataclass(frozen=True)
class Replay:
    """Returned by a pending handler: continue this turn with `text`."""

    text: str


def _one_line(s: str, limit: int) -> str:
    return re.sub(r"\s+", " ", s or "").strip()[:limit].strip()


def _cut_at_word(s: str, limit: int) -> str:
    """One line of at most `limit` characters; a cut lands on a word and says so."""
    line = re.sub(r"\s+", " ", s or "").strip()
    if len(line) <= limit:
        return line
    head = line[:limit - 1]
    if line[limit - 1] != " " and " " in head:
        head = head[:head.rindex(" ")]
    return head.rstrip() + "…"


# The template's own phrase. A nudge that spells it could show a fake action
# line ahead of the real one, so such a nudge is no offer at all.
_TEMPLATE_PHRASE = re.compile(r"say yes and i(?:['’]ll| will)\b", re.I)


def offer_prompt(offer: "Offer") -> str:
    """The one line an offer is shown or spoken as: what "yes" will run,
    first, so it is the part that survives any elision; the nudge after."""
    return f"Say yes and I'll: {offer.action_text} ({offer.text})"


def make_offer(
    kind: str,
    text: str,
    action_text: str,
    *,
    context_app: str,
    now: float,
    ttl_secs: float,
) -> "Offer | None":
    text = _cut_at_word(text, MAX_NUDGE_CHARS)
    action_text = _one_line(action_text, MAX_ACTION_CHARS)
    if not text or not action_text:
        return None
    if _TEMPLATE_PHRASE.search(text):
        return None
    # A model-written action is an utterance, and an utterance starting with
    # "/" is a slash command: runtime config, pairing, revocation. Never one.
    if action_text.startswith("/"):
        return None
    return Offer(kind, text, action_text, context_app, now, ttl_secs)


# ─── Ledger ───────────────────────────────────────────────────────────────────


def _default_local_day(ts: float) -> int:
    return date.fromtimestamp(ts).toordinal()


class OfferLedger:
    def __init__(
        self,
        clock: Callable[[], float] = time.time,
        local_day: Callable[[float], int] = _default_local_day,
    ) -> None:
        self._clock = clock
        self._local_day = local_day
        self._day: int | None = None
        self._count = 0
        self._streak: dict[str, int] = {}
        self._silent_until: dict[str, float] = {}
        self._seen: dict[tuple[str, str], float] = {}
        # Delivered and not yet answered: kind -> (delivered_at, ttl_secs).
        self._open: dict[str, tuple[float, float]] = {}
        # The analyzer thread and the turn loop both write here. Re-entrant so
        # a public method may call another without deadlocking itself.
        self._lock = threading.RLock()

    # Private helpers assume the lock is held; every public method takes it.

    def _sweep_unanswered(self) -> None:
        # An offer nobody answered within its TTL is an ignore. Counted here,
        # lazily, so it is settled before the next decision reads the ledger;
        # popped first, so it is counted exactly once and never after an answer.
        now = self._clock()
        for kind, (at, ttl) in list(self._open.items()):
            if now - at > ttl:
                del self._open[kind]
                self._decline(kind)

    def _roll_day(self) -> None:
        # Forward only: a clock that jumps backwards must not refund the budget.
        today = self._local_day(self._clock())
        if self._day is None or today > self._day:
            self._day = today
            self._count = 0

    def _silenced(self, kind: str) -> bool:
        return self._clock() < self._silent_until.get(kind, 0.0)

    def allowed(self, kind: str, daily_limit: int) -> bool:
        with self._lock:
            self._sweep_unanswered()
            self._roll_day()
            return (daily_limit > 0 and self._count < daily_limit
                    and not self._silenced(kind))

    def allowed_any(self, daily_limit: int, kinds: "Iterable[str] | None" = None) -> bool:
        """Budget left and at least one kind may still be offered.

        With `kinds` (every kind the analyzer can produce), a kind never offered
        is open: one silenced kind must not stop the rest. Without it, only kinds
        seen so far are known, which is the weaker answer."""
        with self._lock:
            self._sweep_unanswered()
            self._roll_day()
            if daily_limit <= 0 or self._count >= daily_limit:
                return False
            if kinds is not None:
                return any(not self._silenced(k) for k in kinds)
            if not self._streak:
                return True
            return not all(self._silenced(k) for k in self._streak)

    def record_delivered(self, offer: Offer) -> None:
        with self._lock:
            self._sweep_unanswered()
            self._roll_day()
            self._count += 1
            now = self._clock()
            self._seen[(offer.kind, offer.action_text.lower())] = now
            self._open[offer.kind] = (now, offer.ttl_secs)

    def record_outcome(self, kind: str, accepted: bool) -> None:
        with self._lock:
            self._open.pop(kind, None)
            if accepted:
                self._streak[kind] = 0
                self._silent_until.pop(kind, None)
                return
            self._decline(kind)

    def _decline(self, kind: str) -> None:
        n = self._streak.get(kind, 0) + 1
        self._streak[kind] = n
        silence = min(BACKOFF_BASE_SECS * (2 ** (n - 1)), BACKOFF_CAP_SECS)
        self._silent_until[kind] = self._clock() + silence

    def seen(self, offer: Offer) -> bool:
        with self._lock:
            self._sweep_unanswered()
            at = self._seen.get((offer.kind, offer.action_text.lower()))
            return at is not None and self._clock() - at < SEEN_COOLDOWN_SECS
