# assistant/io/ui_bus.py
"""What TENKA says, what she was told, and whether she is acting right now.

A process-local fan-out for the desktop notch. Producers in this process call
one method per kind of event; each subscriber gets a plain dict whose `type` is
the method's name (`acting()` publishes `lock`). Nothing here knows the notch
exists: `overlay_manager` subscribes and forwards over its pipe.

Four rules, each enforced here rather than at the call sites, because a call
site is something a future caller forgets:

- **Only the person at this machine is shown.** `user_said` publishes only
  under the local principal. `reply` publishes under the local principal or
  under none at all -- no turn, which is TENKA's own proactive speech -- and
  never under a device's. A Studio turn's text is not displayed as if it had
  been typed here.
- **A secret is never published, except as a secret.** Text that the detectors
  in `core/sensitive_input` recognise, or that answers a question asking for a
  secret, is replaced by its placeholder; the rest goes through
  `redact_secrets`. `secret()` is the one method that carries a body unmasked,
  and it exists so the private card is the only way such text reaches a screen.
- **A subscriber cannot hurt the publisher.** One that raises is logged by
  exception type only -- never the event, which would put a message body in
  the log -- and the others still run.
- **Subscribers never run under the bus lock, and see events in order.** State
  changes and queueing happen under the lock; delivery happens after it is
  released, by whichever caller finds the outbox not already being drained.
  A subscriber may publish, and a second thread may publish mid-delivery:
  both only queue, and the one drainer delivers everything in order.

`confirm` cards come from `pending.py`, not from any handler, and only for a
question whose state declares the answers a button may send. Armed by the
local principal, the card is published with the next reply TENKA gives --
the sentence that asked it -- so its prompt is the real question rather than
a label. A question still open after its handler answered is re-asked the
same way, updating the card in place. A question waits only for a reply of
the turn that armed it (`turn()`), and is dropped when that turn ends.

Layering: io/ -- imports core/ only.
"""
from __future__ import annotations

import collections
import contextlib
import contextvars
import logging
import threading
from typing import Callable, Iterator, Literal

from ..core import sensitive_input
from ..core.principal import LOCAL_PRINCIPAL, current_principal
from ..core.redact import redact_secrets

logger = logging.getLogger("ui_bus")

_current_turn: contextvars.ContextVar["object | None"] =     contextvars.ContextVar("tenka_ui_turn", default=None)
"""The turn in flight, as `UiBus.turn()` marks it; `None` outside any turn.

A question waits for the reply *of the turn that armed it*. Turns run
concurrently -- a scheduled task can fire mid-conversation -- so "the next
reply" alone would let one turn's sentence become another turn's question,
and one turn ending would drop another's question before it was asked."""

NoticeKind = Literal["reminder", "done", "attention"]
NOTICE_KINDS: frozenset[str] = frozenset({"reminder", "done", "attention"})


def _scrub(text: str, *, answer: bool) -> str:
    """`text` as it may be shown. `answer`: this is something the user said."""
    if answer:
        if sensitive_input.is_sensitive(text, LOCAL_PRINCIPAL):
            return sensitive_input.PLACEHOLDER
    elif sensitive_input.looks_secret(text):
        return sensitive_input.PLACEHOLDER
    return redact_secrets(text)


class UiBus:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._subscribers: list[Callable[[dict], None]] = []
        self._acting = 0
        self._mic_on = False
        # card_id -> the event that opened it, in opening order. What a
        # restarted notch needs to be shown again.
        self._open: dict[str, dict] = {}
        # Confirmations waiting for the reply that asks them:
        # card_id -> (answers, the turn that armed it).
        self._awaiting: dict[str, tuple[tuple[str, ...], object | None]] = {}
        self._outbox: collections.deque[dict] = collections.deque()
        self._draining = False
        # Says whether a private card can be seen right now: the notch's
        # manager installs it while it runs (`set_viewer`). None = nobody.
        self._viewer: "Callable[[], bool] | None" = None
        # Question card_id -> the private card showing what it is about
        # (`link_private`). Carried on the confirm event as `private`.
        self._links: dict[str, str] = {}

    # ─── Subscribers ─────────────────────────────────────────────────────────

    def subscribe(self, callback: Callable[[dict], None]) -> None:
        with self._lock:
            self._subscribers.append(callback)

    def unsubscribe(self, callback: Callable[[dict], None]) -> None:
        with self._lock:
            with contextlib.suppress(ValueError):
                self._subscribers.remove(callback)

    def _queue(self, event: dict) -> None:
        """Call with the lock held. Delivered by the next `_flush`."""
        self._outbox.append(event)

    def _flush(self) -> None:
        """Deliver queued events, in order, with the lock released."""
        with self._lock:
            if self._draining:
                return  # the caller already draining will deliver it
            self._draining = True
        try:
            while True:
                with self._lock:
                    if not self._outbox:
                        # Released in the same critical section that saw the
                        # outbox empty, so a publisher that queues next finds
                        # nobody draining and drains it itself.
                        self._draining = False
                        return
                    event = self._outbox.popleft()
                    subscribers = list(self._subscribers)
                for callback in subscribers:
                    try:
                        callback(event)
                    except Exception as e:
                        # The type only. The message may quote the event.
                        logger.warning("[ui_bus] subscriber raised %s on %s",
                                       type(e).__name__, event.get("type"))
        except BaseException:
            with self._lock:
                self._draining = False
            raise

    def _publish(self, event: dict) -> None:
        with self._lock:
            self._queue(event)
        self._flush()

    # ─── Conversation ────────────────────────────────────────────────────────

    def user_said(self, text: str) -> None:
        """Something the person at this machine typed or said."""
        if current_principal.get() != LOCAL_PRINCIPAL:
            return
        if not text or not text.strip():
            return
        self._publish({"type": "user_said", "text": _scrub(text, answer=True)})

    def reply(self, text: str, reply_id: str, final: bool = True, *,
              asks: bool = True) -> None:
        """Something TENKA said.

        Every event carries the whole text of `reply_id` so far, replacing
        what was shown: `final=False` while it is still growing. A reply
        that is not streamed is a single final event.

        `asks=False` for a message that cannot be the question a confirmation
        is waiting for -- a link put beside the reply, not the reply.
        """
        if current_principal.get() not in (None, LOCAL_PRINCIPAL):
            return
        if not text or not text.strip():
            return
        shown = _scrub(text, answer=False)
        with self._lock:
            self._queue({"type": "reply", "text": shown,
                         "reply_id": reply_id, "final": final})
            if final and asks:
                turn = _current_turn.get()
                for card_id, (answers, armed_in) in list(self._awaiting.items()):
                    if armed_in is not turn:
                        continue
                    del self._awaiting[card_id]
                    event = {"type": "confirm", "card_id": card_id,
                             "prompt": shown, "answers": list(answers)}
                    if card_id in self._links:
                        event["private"] = self._links[card_id]
                    self._open_card_locked(event)
        self._flush()

    @contextlib.contextmanager
    def turn(self) -> Iterator[None]:
        """Mark a turn. A question it armed and never asked is dropped when it
        ends, so it cannot attach to a later, unrelated reply."""
        marker = object()
        token = _current_turn.set(marker)
        try:
            yield
        finally:
            _current_turn.reset(token)
            with self._lock:
                for card_id, (_, armed_in) in list(self._awaiting.items()):
                    if armed_in is marker:
                        del self._awaiting[card_id]

    # ─── Who can see a private card ──────────────────────────────────────────

    def set_viewer(self, is_showing: "Callable[[], bool] | None") -> None:
        """Install (or, with None, remove) the check that a private card
        reaches a screen now. The notch's manager installs its own `is_ready`.
        """
        with self._lock:
            self._viewer = is_showing

    def can_show_private(self) -> bool:
        """Would a private card opened now be shown to the person?

        Fails closed: no viewer installed (the notch is switched off, or has
        given up and gone silent), a viewer that says no (not started, not yet
        ready, restarting), or one that raises -- all False. A caller that
        asks the person about what is on a card asks only when this is True.
        """
        with self._lock:
            viewer = self._viewer
        if viewer is None:
            return False
        try:
            return viewer() is True
        except Exception:
            return False

    # ─── Cards ───────────────────────────────────────────────────────────────

    def _open_card_locked(self, event: dict) -> None:
        # Opened again, a card moves to the end, as the notch moves it: the
        # newest private card is the one the person can open, and a restarted
        # notch is shown them in this order.
        self._open.pop(event["card_id"], None)
        self._open[event["card_id"]] = event
        self._queue(event)

    def _open_card(self, event: dict) -> None:
        with self._lock:
            self._open_card_locked(event)
        self._flush()

    def secret(self, card_id: str, kind: str, title: str, body: str,
               forbidden_dirs: list[str], *, note: str = "",
               qr: str = "", done_text: str = "") -> None:
        """A one-time secret for a private card. The only unmasked body.

        `forbidden_dirs`: folders the card may not save the secret into.
        `note`: plain guidance shown beside it. `qr`: text the card draws as
        a QR code (itself secret). `done_text`: what pressing Done says, as
        the keyboard would -- the answer to the question the card belongs
        to; without one, Done only closes the card.
        """
        event = {"type": "secret", "card_id": card_id, "kind": kind,
                 "title": title, "body": body,
                 "forbidden_dirs": list(forbidden_dirs)}
        if note:
            event["note"] = note
        if qr:
            event["qr"] = qr
        if done_text:
            event["done_text"] = done_text
        self._open_card(event)

    def ask_secret(self, card_id: str, title: str, *, note: str = "") -> None:
        """Ask for a secret through a private input instead of the chat."""
        event = {"type": "ask_secret", "card_id": card_id, "title": title}
        if note:
            event["note"] = note
        self._open_card(event)

    def private_card(self, card_id: str) -> "dict | None":
        """`{"type", "kind", "done_text"}` of private card `card_id` if it is
        on screen now; `None` otherwise. Never the body."""
        with self._lock:
            event = self._open.get(card_id)
            if event is None or event.get("type") not in ("secret", "ask_secret"):
                return None
            return {"type": event["type"], "kind": event.get("kind", ""),
                    "done_text": event.get("done_text", "")}

    def private_on_top(self, card_id: str, body: str) -> bool:
        """Is private card `card_id`, showing exactly `body`, the one the
        person can open now?

        The notch shows one private card: the newest open one. A card under a
        newer one cannot be opened until that closes, so what it shows is not
        in front of the person. Fails closed: not open, replaced, showing
        something else, or under another -- all False."""
        with self._lock:
            top = next((e for e in reversed(self._open.values())
                        if e.get("type") in ("secret", "ask_secret")), None)
        return (top is not None and top.get("card_id") == card_id
                and top.get("body") == body)

    def link_private(self, question_id: str, private_id: str) -> None:
        """Private card `private_id` shows what question `question_id` asks
        about. Its confirm card then carries `private`, and the notch offers
        that card -- that one only, and only while it is the one in front --
        from the question. A question already on screen is updated in place."""
        with self._lock:
            self._links[question_id] = private_id
            event = self._open.get(question_id)
            if event is None or event.get("type") != "confirm":
                return
            event = {**event, "private": private_id}
            self._open_card_locked(event)
        self._flush()

    def confirm(self, card_id: str, prompt: str,
                answers: "tuple[str, ...] | list[str]" = ()) -> None:
        """A question the person at this machine can answer from the notch.

        `answers` are the exact texts its buttons send -- what the keyboard
        would. Publishing an open `card_id` again updates that card.
        """
        self._open_card({"type": "confirm", "card_id": card_id,
                         "prompt": prompt, "answers": list(answers)})

    def arm_confirm(self, card_id: str, answers: "tuple[str, ...]") -> None:
        """A new question was armed; publish it with the reply that asks it.

        A card already open for the same id is closed first: it showed the
        old question, and leaving it up until (or unless) the new one is asked
        would put buttons beside a question that is no longer the one they
        answer.
        """
        with self._lock:
            self._links.pop(card_id, None)
            if self._open.pop(card_id, None) is not None:
                self._queue({"type": "close_card", "card_id": card_id,
                             "reason": "replaced"})
            self._awaiting[card_id] = (tuple(answers), _current_turn.get())
        self._flush()

    def reask_confirm(self, card_id: str, answers: "tuple[str, ...]") -> None:
        """The same question, re-asked after its handler answered: the reply
        about to be given replaces the open card's prompt in place."""
        with self._lock:
            self._awaiting[card_id] = (tuple(answers), _current_turn.get())

    def close_card(self, card_id: str, reason: str) -> None:
        """Close a card. Ignored for a card that is not open."""
        with self._lock:
            self._awaiting.pop(card_id, None)
            self._links.pop(card_id, None)
            if self._open.pop(card_id, None) is None:
                return
            self._queue({"type": "close_card", "card_id": card_id,
                         "reason": reason})
        self._flush()

    def close_card_if(self, card_id: str, reason: str,
                      due: Callable[[], bool]) -> bool:
        """Close a card if it is open and `due()` -- asked under the bus lock.

        For a sweeper on another thread. Checking first and closing after
        would let an arm land in between, and the close would then take the
        new question's place in waiting along with the old card. Under the
        lock, an arm either finished before `due()` was asked (so `due()` sees
        it) or has not yet reached the bus (so it arms after the close).
        `due` must not call into the bus.
        """
        with self._lock:
            if card_id not in self._open and card_id not in self._awaiting:
                return False
            if not due():
                return False
            self._awaiting.pop(card_id, None)
            self._links.pop(card_id, None)
            if self._open.pop(card_id, None) is not None:
                self._queue({"type": "close_card", "card_id": card_id,
                             "reason": reason})
        self._flush()
        return True

    def confirm_answers(self, card_id: str) -> "tuple[str, ...] | None":
        """The answers of confirmation card `card_id` if it is on screen now;
        `None` for any other card, or one not (or no longer) shown."""
        with self._lock:
            event = self._open.get(card_id)
            if event is None or event.get("type") != "confirm":
                return None
            return tuple(event["answers"])

    def is_open(self, card_id: str) -> bool:
        with self._lock:
            return card_id in self._open or card_id in self._awaiting

    # ─── Notices ─────────────────────────────────────────────────────────────

    def notice(self, kind: NoticeKind, title: str, body: str) -> None:
        """A reminder, a finished background task, or a failure for the user."""
        if kind not in NOTICE_KINDS:
            raise ValueError(f"notice kind must be one of {sorted(NOTICE_KINDS)}")
        self._publish({"type": "notice", "kind": kind,
                       "title": _scrub(title, answer=False),
                       "body": _scrub(body, answer=False) if body else ""})

    # ─── Acting on the desktop ───────────────────────────────────────────────

    @contextlib.contextmanager
    def acting(self) -> Iterator[None]:
        """Held while TENKA may drive the desktop. Nests; counts across tasks."""
        with self._lock:
            self._acting += 1
            if self._acting == 1:
                self._queue({"type": "lock", "locked": True})
        try:
            # Inside the `try`: a delivery that raised would otherwise leave
            # the count incremented with no `finally` to take it back.
            self._flush()
            yield
        finally:
            with self._lock:
                self._acting -= 1
                if self._acting == 0:
                    self._queue({"type": "lock", "locked": False})
            self._flush()

    def is_acting(self) -> bool:
        with self._lock:
            return self._acting > 0

    # ─── Microphone ──────────────────────────────────────────────────────────

    def mic_state(self, on: bool) -> None:
        """Whether the microphone is recording now (`stt.Recorder`), so the
        notch's mic button shows what really happened. Published on change."""
        with self._lock:
            if self._mic_on == bool(on):
                return
            self._mic_on = bool(on)
            self._queue({"type": "mic_state", "on": self._mic_on})
        self._flush()

    # ─── Replay ──────────────────────────────────────────────────────────────

    def replay(self) -> list[dict]:
        """What a notch that just (re)started needs: lock state, the mic if it
        is recording, open cards."""
        with self._lock:
            mic = ([{"type": "mic_state", "on": True}] if self._mic_on else [])
            return ([{"type": "lock", "locked": self._acting > 0}] + mic
                    + [dict(e) for e in self._open.values()])


ui_bus = UiBus()
