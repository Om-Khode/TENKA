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
