"""Is this a quiet moment? The one gate an unprompted offer must pass.

Every unknown reads as not quiet: a missing signal is never permission.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class QuietSignals:
    processing: bool
    speaking: bool
    recording: bool
    pending_active: bool
    secs_since_key: float | None     # None: nothing is watching the keyboard
    fullscreen: bool | None          # None: could not be determined


def closed_reasons(s: QuietSignals, *, min_typing_idle: float = 8.0) -> list[str]:
    """Every reason the gate is closed, by name; empty means a quiet moment.

    The one definition of the gate: `may_interrupt` is "no reasons", so the
    explanation in the log can never drift from the decision.
    """
    reasons = [name for name in ("processing", "speaking", "recording", "pending_active")
               if getattr(s, name)]
    if s.fullscreen is None:
        reasons.append("fullscreen_unknown")
    elif s.fullscreen:
        reasons.append("fullscreen")
    if s.secs_since_key is None:
        reasons.append("no_keyboard_signal")
    elif s.secs_since_key < min_typing_idle:
        reasons.append("typing")
    return reasons


def may_interrupt(s: QuietSignals, *, min_typing_idle: float = 8.0) -> bool:
    return not closed_reasons(s, min_typing_idle=min_typing_idle)
