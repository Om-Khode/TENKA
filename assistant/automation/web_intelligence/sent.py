"""sent.py — what the last explanation sent to a model, so the person can see it.

`explain._explain_from` is the one call that sends page text to a model. Just
before it does, it records here exactly what the prompt carries: the question
and each piece as the model gets it (`gate.for_model`), and whether that piece
needed the person's yes. "Show me what you sent" puts this on a private card;
"forget what you sent" drops it.

**Held in this process's memory only.** Nothing here is written, logged or
spoken: a restart drops it because there is nowhere else it lives. It is
also dropped by:

- `drop()` -- the person asked, or Stop;
- a newer send, which replaces it (only the last explanation is kept);
- the watch it came from ending or being replaced -- **as soon as TENKA next
  asks the add-on about its watch** (status, failures, requests, explain,
  "what did you send" and Stop ask; setup, new token, undo and forget do
  not). The add-on pushes
  nothing, so until then the record stays. Every answer about the watch
  passes through `note_watch`. A watch that stopped recording but still
  holds its data (`held`) is the same watch: the record stays with it;
- `TTL_S` after it was sent: refused on the next look (`current`), and let go
  by a timer even if nobody looks.

Dropping this record does not unsend anything. It is the person's view of
what left, not a way to take it back.

Pure stdlib, so it can never reach storage or a log by accident.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Callable

#: As long as the add-on keeps what it recorded after a watch stops.
TTL_S = 600.0


@dataclass(frozen=True)
class SentPiece:
    """One piece as the model got it. `reason` is why it needed a yes, or
    `None` when it went without asking (public, and the secret check passed)."""

    text: str
    reason: "str | None"


@dataclass(frozen=True)
class Record:
    question: str
    #: The watch the pieces came from (`startedAt`), or `None` if unknown.
    started_at: "float | None"
    #: Wall-clock seconds, for the card to say when.
    sent_at: float
    pieces: "tuple[SentPiece, ...]"


_lock = threading.Lock()
_record: "Record | None" = None
_expires = 0.0
_timer: "threading.Timer | None" = None
_on_drop: "list[Callable[[], None]]" = []


def _now() -> float:
    return time.monotonic()


def on_drop(callback: "Callable[[], None]") -> None:
    """Call `callback` whenever a record is dropped (to close its card).
    Called outside the lock. An exception from it is swallowed: a card that
    will not close must not stop the others, nor keep the text."""
    _on_drop.append(callback)


def _clear_locked() -> bool:
    """Forget the record. Caller holds `_lock`. True if one was held."""
    global _record, _timer
    had = _record is not None
    _record = None
    if _timer is not None:
        _timer.cancel()
        _timer = None
    return had


def _dropped() -> None:
    for callback in list(_on_drop):
        try:
            callback()
        except Exception:      # noqa: BLE001 -- a card that will not close
            pass               # must not keep the text alive


def remember(question: str, started_at: "float | None",
             pieces: "tuple[SentPiece, ...]") -> None:
    """Record what is about to be sent, replacing any earlier record."""
    global _record, _expires, _timer
    timer = threading.Timer(TTL_S, _lapse)
    timer.daemon = True
    with _lock:
        _clear_locked()
        _record = Record(question, started_at, time.time(), tuple(pieces))
        _expires = _now() + TTL_S
        _timer = timer
    timer.start()


def _lapse() -> None:
    """The timer: let the text go once its time is up.

    A timer can wake a little before `_now()` says the time is up (on Windows
    its wait and the monotonic clock tick differently). Woken early, it waits
    out the rest rather than leave the text held until something next looks."""
    global _timer
    with _lock:
        if _record is None:
            return
        left = _expires - _now()
        if left > 0.001:
            timer = threading.Timer(left, _lapse)
            timer.daemon = True
            _timer = timer
            timer.start()
            return
        _clear_locked()
    _dropped()


def current() -> "Record | None":
    """The record, or `None` if there is none or its time is up."""
    with _lock:
        if _record is None:
            return None
        if _now() < _expires:
            return _record
        _clear_locked()
    _dropped()
    return None


def drop() -> bool:
    """Forget what was sent. True if anything was held."""
    with _lock:
        had = _clear_locked()
    if had:
        _dropped()
    return had


def note_watch(state: object, started_at: object) -> None:
    """The add-on said what it is watching: a record from a watch that has
    ended, or been replaced, is dropped."""
    with _lock:
        rec = _record
        stale = rec is not None and (state == "idle" or started_at is None
                                     or started_at != rec.started_at)
        if stale:
            _clear_locked()
    if stale:
        _dropped()
