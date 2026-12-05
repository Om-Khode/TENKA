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
- **Nothing here blocks.** Subscribers are called inline and must return
  promptly; the pipe writer is the one that queues.

`confirm` cards come from `pending.py`, not from any handler: a non-secret
question armed by the local principal is announced with `arm_confirm`, and the
card is published with the next reply TENKA gives -- which is the sentence
that asked it -- so its prompt is the real question rather than a label.

Layering: io/ -- imports core/ only.
"""
from __future__ import annotations

import contextlib
import logging
import threading
from typing import Callable, Iterator, Literal

from ..core import sensitive_input
from ..core.principal import LOCAL_PRINCIPAL, current_principal
from ..core.redact import redact_secrets

logger = logging.getLogger("ui_bus")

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
        # Re-entrant: a subscriber may publish in response to an event.
        self._lock = threading.RLock()
        self._subscribers: list[Callable[[dict], None]] = []
        self._acting = 0
        # card_id -> the event that opened it, in opening order. What a
        # restarted notch needs to be shown again.
        self._open: dict[str, dict] = {}
        # Confirmations armed but not yet asked: published with the next reply.
        self._awaiting: list[str] = []

    # ─── Subscribers ─────────────────────────────────────────────────────────

    def subscribe(self, callback: Callable[[dict], None]) -> None:
        with self._lock:
            self._subscribers.append(callback)

    def unsubscribe(self, callback: Callable[[dict], None]) -> None:
        with self._lock:
            with contextlib.suppress(ValueError):
                self._subscribers.remove(callback)

    def _publish(self, event: dict) -> None:
        with self._lock:
            subscribers = list(self._subscribers)
            for callback in subscribers:
                try:
                    callback(event)
                except Exception as e:
                    # The type only. The message may quote the event.
                    logger.warning("[ui_bus] subscriber raised %s on %s",
                                   type(e).__name__, event.get("type"))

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

        `final=False` carries the next piece of reply `reply_id`; `final=True`
        carries its whole text, replacing the pieces. A reply that is not
        streamed is a single final event.

        `asks=False` for a message that cannot be the question a confirmation
        just armed is waiting for -- a link put beside the reply, not the reply.
        """
        if current_principal.get() not in (None, LOCAL_PRINCIPAL):
            return
        if not text or not text.strip():
            return
        shown = _scrub(text, answer=False)
        with self._lock:
            self._publish({"type": "reply", "text": shown,
                           "reply_id": reply_id, "final": final})
            if final and asks:
                awaiting, self._awaiting = self._awaiting, []
                for card_id in awaiting:
                    self.confirm(card_id, shown)

    # ─── Cards ───────────────────────────────────────────────────────────────

    def _open_card(self, event: dict) -> None:
        with self._lock:
            self._open[event["card_id"]] = event
            self._publish(event)

    def secret(self, card_id: str, kind: str, title: str, body: str,
               forbidden_dirs: list[str]) -> None:
        """A one-time secret for a private card. The only unmasked body."""
        self._open_card({"type": "secret", "card_id": card_id, "kind": kind,
                         "title": title, "body": body,
                         "forbidden_dirs": list(forbidden_dirs)})

    def ask_secret(self, card_id: str, title: str) -> None:
        """Ask for a secret through a private input instead of the chat."""
        self._open_card({"type": "ask_secret", "card_id": card_id,
                         "title": title})

    def confirm(self, card_id: str, prompt: str) -> None:
        """A question the person at this machine can answer from the notch."""
        self._open_card({"type": "confirm", "card_id": card_id,
                         "prompt": prompt})

    def arm_confirm(self, card_id: str) -> None:
        """A question was armed; publish it with the reply that asks it.

        A no-op while that card is already open or waiting, so re-arming the
        same question -- or trimming its payload -- does not attach some later,
        unrelated reply to it as its prompt.
        """
        with self._lock:
            if card_id in self._open or card_id in self._awaiting:
                return
            self._awaiting.append(card_id)

    def close_card(self, card_id: str, reason: str) -> None:
        """Close a card. Ignored for a card that is not open."""
        with self._lock:
            if card_id in self._awaiting:
                self._awaiting.remove(card_id)
            if self._open.pop(card_id, None) is None:
                return
            self._publish({"type": "close_card", "card_id": card_id,
                           "reason": reason})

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
                self._publish({"type": "lock", "locked": True})
        try:
            yield
        finally:
            with self._lock:
                self._acting -= 1
                if self._acting == 0:
                    self._publish({"type": "lock", "locked": False})

    def is_acting(self) -> bool:
        with self._lock:
            return self._acting > 0

    # ─── Replay ──────────────────────────────────────────────────────────────

    def replay(self) -> list[dict]:
        """What a notch that just (re)started needs: lock state, open cards."""
        with self._lock:
            return ([{"type": "lock", "locked": self._acting > 0}]
                    + [dict(e) for e in self._open.values()])


ui_bus = UiBus()
