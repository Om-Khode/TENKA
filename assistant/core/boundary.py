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
            was_playing = self._was_playing.get(app)
            self._was_playing[app] = False
            # State found on attaching may belong to another tab of the same
            # app, finished long ago: it is never something that just ended.
            if not was_playing or event.get("initial"):
                return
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
_CLOCK_SLACK_SECS = 5.0


class ReturnDetector:
    """A real key after a long absence (or a sleep).

    The system idle timer counts keyboard and mouse, so it says when the user
    left; but TENKA's own input resets it too, so coming back needs a key the
    keyboard clock did not mark as synthesised. A return made with the mouse
    alone is noticed at the first key.
    """

    def __init__(self, *, away_secs: float = 1200.0) -> None:
        self._away = away_secs
        self._last_tick: float | None = None
        self._away_since: float | None = None
        self._front_app: str | None = None
        self._had_snapshot = False
        self._media_last = False
        self._media_when_left = False

    def tick(self, *, now: float, idle_secs: float | None, key_secs: float | None,
             front_app: str | None, has_snapshot: bool,
             media_playing: bool) -> Boundary | None:
        previous, self._last_tick = self._last_tick, now
        media_before, self._media_last = self._media_last, media_playing
        if (self._away_since is None and previous is not None
                and now - previous >= self._away):
            self._away_since = previous
            self._media_when_left = media_before
        if self._away_since is None:
            if idle_secs is None:
                return None
            if idle_secs >= self._away:
                self._away_since = now - idle_secs
                self._media_when_left = media_playing
            elif idle_secs < _ACTIVE_IDLE_SECS:
                self._front_app, self._had_snapshot = front_app, has_snapshot
            return None
        # The two clocks are read separately, so the last key before leaving
        # can look a moment newer than the absence it started.
        if key_secs is None or key_secs >= now - self._away_since - _CLOCK_SLACK_SECS:
            return None
        away = now - self._away_since
        self._away_since = None
        return Boundary("returned", now, {
            "away_secs": round(away), "front_app": self._front_app,
            "had_snapshot": self._had_snapshot,
            # Watching hands-off looks the same as leaving the desk.
            "media_playing": self._media_when_left})
