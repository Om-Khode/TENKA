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


def may_interrupt(s: QuietSignals, *, min_typing_idle: float = 8.0) -> bool:
    if s.processing or s.speaking or s.recording or s.pending_active:
        return False
    if s.fullscreen is None or s.fullscreen:
        return False
    if s.secs_since_key is None or s.secs_since_key < min_typing_idle:
        return False
    return True
