"""What the user appears to be doing: one in-memory summary, never persisted.

The excerpt a summary was derived from does not pass through here. Only the
model's short labels do, and those are redacted and capped first.
"""
from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass

from .redact import redact_secrets_strict

ACTIVITIES = ("writing", "coding", "reading", "searching", "chatting",
              "other", "unknown")

_MAX_LABEL = 60


@dataclass(frozen=True)
class Reading:
    app: str
    activity: str
    topic: str | None
    guess: str | None
    confidence: float


@dataclass(frozen=True)
class WorldState:
    app: str
    activity: str
    topic: str | None
    guess: str | None
    since: float          # when this activity was first seen
    observed_at: float    # the last reading of it


# ─── Parsing a model reply ───────────────────────────────────────────────────

def _label(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        cleaned = redact_secrets_strict(value)
    except Exception:  # noqa: BLE001 -- unredacted text is never kept
        return None
    return " ".join(cleaned.split())[:_MAX_LABEL] or None


def parse_reading(app: str, raw: str | None, *,
                  min_confidence: float) -> Reading | None:
    """A model reply as a `Reading`, or `None` for anything malformed."""
    if not raw:
        return None
    text = re.sub(r"^```(?:json)?|```$", "", raw.strip()).strip()
    try:
        data = json.loads(text)
        activity = data["activity"]
        confidence = data["confidence"]
        topic = data.get("topic")
        guess = data.get("guess")
    except (ValueError, KeyError, TypeError, AttributeError):
        return None

    if activity not in ACTIVITIES:
        return None
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        return None
    if not 0.0 <= confidence <= 1.0:
        return None
    if any(v is not None and not isinstance(v, str) for v in (topic, guess)):
        return None

    if confidence < min_confidence or activity == "unknown":
        return Reading(app, "unknown", None, None, float(confidence))
    return Reading(app, activity, _label(topic), _label(guess), float(confidence))


# ─── The summary ─────────────────────────────────────────────────────────────

def _words(topic: str) -> set[str]:
    return {w for w in re.findall(r"\w+", topic.casefold()) if len(w) >= 4}


def _same_activity(old: WorldState, new: Reading) -> bool:
    """Decided in code, so an earlier summary is never sent to a model."""
    if old.app != new.app or old.activity != new.activity:
        return False
    if new.activity == "unknown":
        return False
    if old.topic is None or new.topic is None:
        return old.topic is None and new.topic is None
    if old.topic.casefold() == new.topic.casefold():
        return True
    return bool(_words(old.topic) & _words(new.topic))


class ActivityStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: WorldState | None = None

    def update(self, reading: Reading | None, *, now: float,
               expiry_secs: float | None = None) -> None:
        if reading is None:
            return
        with self._lock:
            old = self._state
            if (old is not None and expiry_secs is not None
                    and now - old.observed_at > expiry_secs):
                old = None
            since = old.since if old and _same_activity(old, reading) else now
            self._state = WorldState(reading.app, reading.activity,
                                     reading.topic, reading.guess, since, now)

    def get(self, *, now: float, expiry_secs: float) -> WorldState | None:
        with self._lock:
            state = self._state
            if state is not None and now - state.observed_at > expiry_secs:
                self._state = state = None
            return state

    def clear(self) -> None:
        with self._lock:
            self._state = None
