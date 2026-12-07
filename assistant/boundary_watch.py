"""
Watch for task boundaries and write them down. It never speaks.

Every outside reading is injected by `main.py`. After a boundary the quiet gate
is sampled for two minutes, so the record can answer "could she have said
something in time?" before anything is ever allowed to.
"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Callable

from . import config
from .core import boundary_log
from .core.boundary import Boundary, MediaEndDetector, ReturnDetector

logger = logging.getLogger("boundary_watch")

_SAMPLE_AFTER_SECS = (0, 30, 60, 120)
_SAME_APP_AFTER_SECS = 60
_TICK_SECS = 5.0


def _safe(fn: Callable, fallback):
    try:
        return fn()
    except Exception as e:  # noqa: BLE001
        logger.debug("[BOUNDARY] reading failed: %s", type(e).__name__)
        return fallback


class BoundaryWatch:
    def __init__(self, *, path: Path, idle_fn: Callable, gate_fn: Callable,
                 key_fn: Callable, snapshot_fn: Callable,
                 media: MediaEndDetector, returned: ReturnDetector,
                 clock: Callable[[], float] = time.time) -> None:
        self._path = path
        self._idle, self._gate = idle_fn, gate_fn
        self._key, self._snapshot = key_fn, snapshot_fn
        self._media, self._returned = media, returned
        self._clock = clock
        self._front_app: str | None = None
        self._media_playing = False
        # [boundary, offsets still to sample, record being built]
        self._open: list[tuple[Boundary, list[int], dict]] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._bus = None

    def on_bus_event(self, event: dict) -> None:
        """Runs on the event-bus thread: update state only."""
        etype = event.get("event_type")
        if etype == "window_focus":
            self._front_app = event.get("source_app") or None
        elif etype == "media_playback":
            self._media_playing = event.get("status") == "playing"
            self._media.on_playback(event, now=self._clock())

    def tick(self) -> None:
        now = self._clock()
        found = [
            self._returned.tick(
                now=now, idle_secs=_safe(self._idle, None),
                key_secs=_safe(self._key, None), front_app=self._front_app,
                has_snapshot=_safe(self._snapshot, False),
                media_playing=self._media_playing),
            self._media.tick(now=now),
        ]
        for b in found:
            if b is not None:
                logger.info("[BOUNDARY] %s", b.kind)
                record = {"kind": b.kind, "at": b.at, **b.context, "samples": []}
                if b.kind == "returned":
                    record["same_app"] = None
                self._open.append((b, list(_SAMPLE_AFTER_SECS), record))
        self._sample(now)

    def _sample(self, now: float) -> None:
        still_open = []
        for b, due, record in self._open:
            elapsed = now - b.at
            reached = [d for d in due if elapsed >= d]
            if reached:
                # Targets already overdue share one reading, stamped with when
                # it was really taken.
                closed = _safe(self._gate, ["gate_unknown"])
                record["samples"].append({"after": int(elapsed), "closed": list(closed)})
                due = due[len(reached):]
                before = b.context.get("front_app")
                if (b.kind == "returned" and _SAME_APP_AFTER_SECS in reached
                        and before and self._front_app):
                    record["same_app"] = before == self._front_app
            if due:
                still_open.append((b, due, record))
            else:
                boundary_log.append(self._path, record)
        self._open = still_open

    def _run(self) -> None:
        while not self._stop.wait(_TICK_SECS):
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001 -- one bad tick must not end it
                logger.warning("[BOUNDARY] tick failed: %s", type(e).__name__)

    def start(self, bus) -> None:
        self._bus = bus
        bus.add_event_listener(self.on_bus_event)
        self._thread = threading.Thread(target=self._run, name="boundary-watch",
                                        daemon=True)
        self._thread.start()
        logger.info("[BOUNDARY] recording to %s", self._path.name)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        if self._bus is not None:
            self._bus.remove_event_listener(self.on_bus_event)
            self._bus = None
        for _, _, record in self._open:
            boundary_log.append(self._path, record)
        self._open = []


def start_if_enabled(bus, **readers) -> BoundaryWatch | None:
    """A running watcher, or `None` when it is off or cannot start."""
    if not config.BOUNDARY_LOG_ENABLED:
        return None
    try:
        watch = BoundaryWatch(
            path=config.SANDBOX_DIR / "boundaries.jsonl",
            media=MediaEndDetector(
                settle_secs=config.BOUNDARY_MEDIA_SETTLE_SECS,
                min_duration_secs=config.BOUNDARY_MEDIA_MIN_DURATION_SECS),
            returned=ReturnDetector(away_secs=config.BOUNDARY_AWAY_SECS),
            **readers)
        watch.start(bus)
    except Exception as e:  # noqa: BLE001 -- optional; never stops startup
        logger.warning("[BOUNDARY] could not start: %s", e)
        return None
    return watch
