# assistant/io/status_broadcaster.py
"""status broadcaster.

Singleton that handlers call to announce phase changes. Fans out to
in-proc subscribers (callbacks) and an optional IPC sink -- the overlay
manager's `send`, which queues for the pipe and never blocks. Rate-limited
(50ms per phase) and deduped to avoid flooding the pipe during fast click
loops.

`v` on these events is the status event's own shape version (2: adds
`step` and `tier`), which Studio's status frame carries. The overlay pipe
stamps its own protocol version when it encodes a line (`overlay/ipc.py`).

Layering: io/ — may import core/abort + config only.
"""
from __future__ import annotations

import enum
import logging
import threading
import time
from typing import Callable

logger = logging.getLogger("status_broadcaster")

_PROTOCOL_VERSION = 2
_RATE_LIMIT_SECS = 0.05


# ─── Phase enum ───────────────────────────────────────────────────────────────

class StatusPhase(enum.Enum):
    IDLE = "IDLE"
    LISTENING = "LISTENING"
    THINKING = "THINKING"
    PLANNING = "PLANNING"
    READING = "READING"
    CLICKING = "CLICKING"
    TYPING = "TYPING"
    BROWSING = "BROWSING"
    VISION = "VISION"
    HEALING = "HEALING"
    SPEAKING = "SPEAKING"
    DONE = "DONE"
    STOPPED = "STOPPED"  # user pressed ESC mid-task


# Valid `tier` literals — match design's TIER_META keys
TIERS = frozenset({"vision", "native", "browser"})


# ─── Rotating detail labels ───────────────────────────────────────────────────
# When a handler has nothing specific to put in `detail`, it rotates through
# one of these so the status never reads as the literal word "step" or
# "loop 3".

VISION_LOOP_LABELS = (
    "scanning the screen",
    "checking the result",
    "deciding next move",
    "looking for the goal",
    "comparing to plan",
    "double-checking",
)

CODE_GEN_LABELS = (
    "drafting code",
    "rewriting after error",
    "trying a different approach",
    "polishing the call",
    "tightening the fix",
)

# Used when an action object doesn't expose a `.type` we can render
READING_FALLBACK_LABELS = (
    "reading text",
    "finding the element",
    "looking around",
)


def rotating_label(table: tuple[str, ...], idx: int) -> str:
    if not table:
        return ""
    return table[idx % len(table)]


# ─── Broadcaster ──────────────────────────────────────────────────────────────

class StatusBroadcaster:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sink: Callable[[dict], None] | None = None
        self._subscribers: list[Callable[[dict], None]] = []
        self._last_event: tuple[str, str, bool] | None = None
        self._last_ts_per_phase: dict[str, float] = {}

    # ─── IPC attachment ───────────────────────────────────────────────────────

    def attach_ipc(self, sink: Callable[[dict], None]) -> None:
        """`sink` gets every event after the subscribers. It must not block:
        `set()` is called from handlers mid-task."""
        with self._lock:
            self._sink = sink

    def detach_ipc(self) -> None:
        with self._lock:
            self._sink = None

    # ─── In-proc pub/sub ──────────────────────────────────────────────────────

    def subscribe(self, callback: Callable[[dict], None]) -> None:
        with self._lock:
            self._subscribers.append(callback)

    # ─── Main publish method ──────────────────────────────────────────────────

    def set(self, phase: StatusPhase, *, detail: str = "",
            cursor_follows: bool = False,
            step: tuple[int, int] | None = None,
            tier: str | None = None) -> None:
        if not isinstance(phase, StatusPhase):
            raise TypeError(f"phase must be StatusPhase enum, got {type(phase).__name__}")
        if tier is not None and tier not in TIERS:
            raise ValueError(f"tier must be one of {sorted(TIERS)} or None, got {tier!r}")
        if step is not None:
            if not (isinstance(step, tuple) and len(step) == 2):
                raise TypeError(f"step must be (n, total) tuple or None, got {step!r}")
        now = time.time()
        key = (phase.value, detail, cursor_follows, step, tier)

        with self._lock:
            # Dedupe: identical full event tuple skipped
            if key == self._last_event:
                return
            # Rate-limit per phase (IDLE is exempt — always fires transitions)
            if phase is not StatusPhase.IDLE:
                last = self._last_ts_per_phase.get(phase.value, 0.0)
                if (now - last) < _RATE_LIMIT_SECS:
                    return
            self._last_event = key
            self._last_ts_per_phase[phase.value] = now
            subs = list(self._subscribers)
            sink = self._sink

        event: dict = {
            "v": _PROTOCOL_VERSION,
            "type": "status",
            "phase": phase.value,
            "detail": detail,
            "cursor_follows": cursor_follows,
            "step": [step[0], step[1]] if step else None,
            "tier": tier,
            "ts": now,
        }
        # Fire in-proc subscribers first (never blocked by IPC)
        for cb in subs:
            try:
                cb(event)
            except Exception as e:
                logger.warning("[status] subscriber raised: %s", e)
        # Then hand to the IPC sink if attached
        if sink is not None:
            try:
                sink(event)
            except Exception as e:
                logger.warning("[status] IPC sink raised %s", type(e).__name__)


# ─── Module singleton ─────────────────────────────────────────────────────────

status = StatusBroadcaster()
