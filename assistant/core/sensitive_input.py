"""Is the next thing said or typed something that must never be written down?

Two independent answers. A pending question whose answer is a secret masks
whatever its owner says next (`PendingState(sensitive_input=True)` registers
itself here). A detector masks text that is recognisably a secret, whoever
sent it and whether or not anything asked. Every site that would log, store or
forward such text uses `PLACEHOLDER` instead.

Lives in `core/` because the earliest of those sites are in `io/` -- speech
recognition and the bridge see the text before any turn exists -- and `io/`
may not import `pending.py`. Both kinds register from above; this module knows
neither which questions nor what a secret looks like.
"""
from .principal import LOCAL_PRINCIPAL

PLACEHOLDER = "<sensitive input>"

_states: list = []
_detectors: list = []


def register(state) -> None:
    """Track a state exposing `active` and `owned_by(principal)`."""
    _states.append(state)


def register_detector(detector) -> None:
    """Add a predicate over text: True means "this is itself a secret"."""
    _detectors.append(detector)


def armed_for(principal: "str | None") -> bool:
    """True while `principal` owes an answer that is a secret."""
    return any(s.active and s.owned_by(principal) for s in list(_states))


def any_armed() -> bool:
    """True while any question whose answer is a secret is open, for anyone.
    A detector may read near-misses as the secret then, and only then."""
    return any(s.active for s in list(_states))


def looks_secret(text: str) -> bool:
    """True if any detector recognises `text`, regardless of who sent it."""
    return any(detector(text) for detector in list(_detectors))


def masked(text: str) -> str:
    """`text`, or the placeholder if a detector recognises it. For text that
    did not come from a person at all -- what TENKA read off the clipboard --
    where no question was asked and only its shape can tell."""
    return PLACEHOLDER if text and looks_secret(text) else text


def masked_lines(text: str) -> str:
    """`text` with each line a detector recognises replaced by the
    placeholder. For text read off the screen, where a secret is often one
    line among others (a saved key file: a title, the key, a warning)."""
    if not text:
        return text
    return "\n".join(masked(line.strip()) if line.strip() else line
                     for line in text.split("\n"))


def is_sensitive(text: str, principal: "str | None") -> bool:
    return armed_for(principal) or looks_secret(text)


def loggable(text: str, principal: "str | None" = LOCAL_PRINCIPAL) -> str:
    """`text`, or the placeholder. The default suits capture at this machine."""
    return PLACEHOLDER if is_sensitive(text, principal) else text
