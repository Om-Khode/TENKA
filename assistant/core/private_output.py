"""private_output.py — Remembers that something private has been read.

A script that can read the user's files or messages has no internet, but what it
prints could still leave in a later step. The runner marks such a run; whoever
cares about its output watches for the mark.

Pure stdlib.
"""

import contextlib
import contextvars


class Watch:
    """Whether anything private was read while this was open."""

    def __init__(self) -> None:
        self.private = False


# The Watch objects are shared, not copied, so a mark made on another thread or
# in a child task reaches whoever opened them.
_watches: contextvars.ContextVar[tuple[Watch, ...]] = contextvars.ContextVar(
    "private_watches", default=())
_session_private = False


@contextlib.contextmanager
def watching():
    watch = Watch()
    token = _watches.set(_watches.get() + (watch,))
    try:
        yield watch
    finally:
        _watches.reset(token)


def mark_private() -> None:
    global _session_private
    _session_private = True
    for watch in _watches.get():
        watch.private = True


def session_has_private() -> bool:
    """True once anything private has been read since TENKA started."""
    return _session_private


# ─── A turn whose reply must not be replayed to a model ──────────────────────
# Some replies carry text TENKA did not write -- words from a web page's own
# files, or the name of a file it loaded. The reply is still shown and saved
# (it is the person's transcript), but it is saved with `page_derived`, and
# every reader that hands turns to a model drops such a turn whole
# (`storage.repos.memory.MODEL_VISIBLE`). Its text is not logged either
# (`loggable_reply`). `main.py` opens one note per turn and reads it at both
# places a turn is saved; a handler, however deep, marks it.

class HistoryNote:
    """Whether the turn in flight asked to be kept out of model history."""

    def __init__(self) -> None:
        self.kept_out = False


# Shared, not copied, for the reason `_watches` is: a mark made in a child
# task or on another thread reaches the turn that opened the note.
_history_note: contextvars.ContextVar["HistoryNote | None"] = \
    contextvars.ContextVar("history_note", default=None)


def begin_turn_history() -> "contextvars.Token":
    """Open the note for one turn. Reset the token when the turn ends."""
    return _history_note.set(HistoryNote())


def end_turn_history(token: "contextvars.Token") -> None:
    _history_note.reset(token)


def keep_out_of_history() -> None:
    """Save the turn in flight with `page_derived`, and keep its reply out of
    the log.

    A no-op outside a turn: nothing saves a conversation row there."""
    note = _history_note.get()
    if note is not None:
        note.kept_out = True


def kept_out_of_history() -> bool:
    """Did anything in the turn in flight ask to be kept out?"""
    note = _history_note.get()
    return note is not None and note.kept_out


#: What the log shows in place of a reply carrying page text.
PAGE_REPLY = "<page-derived reply>"


def loggable_reply(text):
    """`text`, or a placeholder when the turn in flight is kept out: the page
    may have written it, and `debug.log` is not the person's transcript."""
    return PAGE_REPLY if kept_out_of_history() else text
