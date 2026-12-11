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
