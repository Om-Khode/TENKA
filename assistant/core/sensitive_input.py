"""Is the next thing said or typed something that must never be written down?

Some pending questions are answered with a secret. While one is armed, every
site that would log or store the answer writes `PLACEHOLDER` instead.

Lives in `core/` because the earliest of those sites are in `io/` -- speech
recognition and the bridge see the text before any turn exists -- and `io/`
may not import `pending.py`. `PendingState(sensitive_input=True)` registers
itself here; nothing here knows which questions those are.
"""
from .principal import LOCAL_PRINCIPAL

PLACEHOLDER = "<sensitive input>"

_states: list = []


def register(state) -> None:
    """Track a state exposing `active` and `owned_by(principal)`."""
    _states.append(state)


def armed_for(principal: "str | None") -> bool:
    """True while `principal` owes an answer that is a secret."""
    return any(s.active and s.owned_by(principal) for s in list(_states))


def loggable(text: str, principal: "str | None" = LOCAL_PRINCIPAL) -> str:
    """`text`, or the placeholder. The default suits capture at this machine."""
    return PLACEHOLDER if armed_for(principal) else text
