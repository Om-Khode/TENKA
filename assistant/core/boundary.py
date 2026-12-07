"""
Task boundaries: the cheap moments to be interrupted, one detector per kind.

Pure stdlib state machines with the clock passed in. The kinds share only the
`Boundary` value they emit. Nothing here knows about any specific app, and
nothing here speaks.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass


@dataclass(frozen=True)
class Boundary:
    kind: str
    at: float
    context: dict


# ─── Media ended ──────────────────────────────────────────────────────────────


class MediaEndDetector:
    """A playback reached its end and nothing started within the settle window.

    Players report a natural end as paused, stopped or closed, so the status
    never decides alone: the reported position has to be at the end.
    """

    def __init__(self, *, settle_secs: float = 20.0, min_duration_secs: float = 60.0,
                 tolerance_secs: float = 3.0) -> None:
        self._settle = settle_secs
        self._min_duration = min_duration_secs
        self._tolerance = tolerance_secs
        self._was_playing: dict[str, bool] = {}
        self._pending: Boundary | None = None
        # Reports arrive on the event-bus thread, ticks on the watcher's.
        self._lock = threading.Lock()

    def on_playback(self, event: dict, *, now: float) -> None:
        app = event.get("source_app") or ""
        with self._lock:
            if event.get("status") == "playing":
                self._was_playing[app] = True
                self._pending = None
                return
            if not self._was_playing.get(app):
                return
            self._was_playing[app] = False
            position = event.get("position_secs")
            duration = event.get("duration_secs")
            if (position is None or duration is None
                    or duration < self._min_duration
                    or position < duration - self._tolerance):
                return
            self._pending = Boundary(
                "media_ended", now, {"source_app": app, "duration_secs": duration})

    def tick(self, *, now: float) -> Boundary | None:
        with self._lock:
            pending = self._pending
            if pending is None or now - pending.at < self._settle:
                return None
            self._pending = None
            return pending


# ─── Returned ─────────────────────────────────────────────────────────────────

# Input this recent means the user is at the desk, so what is on screen is
# theirs. The activity snapshot expires long before an absence is declared.
_ACTIVE_IDLE_SECS = 60.0


class ReturnDetector:
    """Input resumed after a long absence (or a sleep).

    TENKA's own synthetic input resets the system idle timer, so nothing is
    concluded while she is busy, and afterwards only input newer than that.
    """

    def __init__(self, *, away_secs: float = 1200.0) -> None:
        self._away = away_secs
        self._last_tick: float | None = None
        self._away_since: float | None = None
        self._was_busy = False
        self._busy_ended_at: float | None = None
        self._front_app: str | None = None
        self._had_snapshot = False

    def tick(self, *, now: float, idle_secs: float | None, busy: bool,
             front_app: str | None, has_snapshot: bool) -> Boundary | None:
        previous, self._last_tick = self._last_tick, now
        if (self._away_since is None and previous is not None
                and now - previous >= self._away):
            self._away_since = previous
        if busy:
            self._was_busy = True
            return None
        if self._was_busy:
            self._was_busy, self._busy_ended_at = False, now
        if idle_secs is None:
            return None
        if self._away_since is None:
            if idle_secs >= self._away:
                self._away_since = now - idle_secs
            elif idle_secs < _ACTIVE_IDLE_SECS:
                self._front_app, self._had_snapshot = front_app, has_snapshot
            return None
        if idle_secs >= self._away:
            return None
        if self._busy_ended_at is not None and idle_secs >= now - self._busy_ended_at:
            return None
        away = now - self._away_since
        self._away_since = self._busy_ended_at = None
        return Boundary("returned", now, {
            "away_secs": round(away), "front_app": self._front_app,
            "had_snapshot": self._had_snapshot})
