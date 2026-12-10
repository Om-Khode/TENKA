"""Notice a typing pause or an app switch, then label what is in front of the user.

Listeners only record that something happened; one worker thread does the
reading. Which keys were pressed is never looked at. The excerpt lives in local
variables for one pass and is neither stored nor logged. TENKA's own windows
(the notch) are never read, and a recognisable secret is masked before
anything else sees the excerpt.
"""
from __future__ import annotations

import hashlib
import logging
import os
import sys
import threading
import time
from typing import Callable

from .. import config
from ..core import sensitive_input
from ..core.activity import ActivityStore, parse_reading
from ..core.redact import redact_secrets_strict
from ..llm.contracts import ask_for_activity
from .activity_policy import policy_for, stricter
from .focus_reader import read_focused_control

logger = logging.getLogger("activity")

_FOCUS_SETTLE_SECS = 1.0
_TICK_SECS = 0.5

activity_store = ActivityStore()


def _synthetic_input() -> bool:
    """TENKA is typing. A module that was never imported cannot be."""
    for module, flag in (("assistant.automation.vision.agent", "_agent_typing"),
                         ("assistant.automation.native", "_app_typing")):
        if getattr(sys.modules.get(module), flag, False):
            return True
    return False


def _own_process(pid: int) -> bool:
    """TENKA itself, or a process it started -- the notch, where the person
    types to TENKA. Never read as activity: that text is TENKA's own input."""
    me = os.getpid()
    if pid == me:
        return True
    try:
        import psutil
        return any(p.pid == me for p in psutil.Process(pid).parents())
    except Exception:  # noqa: BLE001 -- gone, or not ours to inspect
        return False


def _policy(app: str) -> str:
    return policy_for(app, overrides=config.ACTIVITY_APP_POLICIES,
                      default=config.ACTIVITY_DEFAULT_POLICY)


_MIN_TEXT_CHARS = 20  # less than this says nothing about an activity


def _route(app: str, window_app: str) -> str:
    return stricter(_policy(app), _policy(window_app or app))


def _key_callback(note: Callable[[], None]) -> Callable:
    """The key is received and deliberately not passed on. `injected` marks
    synthesised input, TENKA's own included, whichever code path sent it."""
    def on_press(_key, injected=False):
        if not injected:
            note()
    return on_press


class ActivityWatcher:
    def __init__(
        self,
        store: ActivityStore,
        *,
        reader: Callable = read_focused_control,
        ask: Callable = ask_for_activity,
        clock: Callable[[], float] = time.monotonic,
        synthetic: Callable[[], bool] = _synthetic_input,
        own_process: Callable[[int], bool] = _own_process,
    ) -> None:
        self._store, self._reader, self._ask = store, reader, ask
        self._clock, self._synthetic = clock, synthetic
        self._own_process = own_process
        self._lock = threading.Lock()
        self._keys = 0
        self._last_key = 0.0
        self._seen_key = False
        self._focus_at: float | None = None
        self._last_call: float | None = None  # last time a model was asked
        self._held = False                    # a trigger waiting for the gap
        self._last_read = None                # (digest, Reading), never the text
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._listener = None
        self._bus = None

    # ─── Triggers ────────────────────────────────────────────────────────

    def note_key(self) -> None:
        if self._synthetic():
            return
        with self._lock:
            self._keys += 1
            self._last_key = self._clock()
            self._seen_key = True

    def seconds_since_input(self) -> float | None:
        """Age of the last real key, whichever key it was; `None` before any."""
        with self._lock:
            if not self._seen_key:
                return None
            return self._clock() - self._last_key

    def note_focus_change(self) -> None:
        with self._lock:
            self._focus_at = self._clock()

    def _take_trigger(self, now: float) -> bool:
        with self._lock:
            due = False
            if self._focus_at is not None and now - self._focus_at >= _FOCUS_SETTLE_SECS:
                self._focus_at = None
                due = True
            if (self._keys >= config.ACTIVITY_MIN_CHARS
                    and now - self._last_key >= config.ACTIVITY_PAUSE_SECS):
                self._keys = 0
                due = True
            return due

    def tick(self) -> None:
        now = self._clock()
        fired = self._take_trigger(now)
        if not (fired or self._held):
            return
        # The gap limits model calls. A trigger inside it waits and runs once.
        if (self._last_call is not None
                and now - self._last_call < config.ACTIVITY_MIN_GAP_SECS):
            if not self._held:
                logger.info("[ACTIVITY] trigger held: %ds since the last model call",
                            now - self._last_call)
                self._held = True
            return
        self._held = False
        try:
            self._observe()
        except Exception as e:  # noqa: BLE001 -- type only: a message can quote text
            logger.warning("[ACTIVITY] reading failed: %s", type(e).__name__)

    # ─── One reading ─────────────────────────────────────────────────────

    def _observe(self) -> None:
        if not config.ACTIVITY_ENABLED:
            return
        got = self._reader(limit=config.ACTIVITY_EXCERPT_CHARS,
                           allowed=lambda app: _policy(app) != "off",
                           skip_pid=self._own_process)
        if got.status != "ok":
            logger.debug("[ACTIVITY] nothing read from %s: %s", got.app, got.status)
            return
        # A recognisable secret (a recovery phrase, a device token) becomes
        # the placeholder before the pattern redaction. The whole excerpt
        # first, as one line (a phrase wrapped over several lines), then
        # line by line (a phrase that is one line among others).
        whole = sensitive_input.masked(" ".join(got.text.split()))
        excerpt = redact_secrets_strict(
            whole if whole == sensitive_input.PLACEHOLDER
            else sensitive_input.masked_lines(got.text))
        route = _route(got.app, got.window_app)
        if route == "off":
            return
        if len(excerpt.strip()) < _MIN_TEXT_CHARS:
            logger.info("[ACTIVITY] %s: too short (%d chars)",
                        got.app, len(excerpt.strip()))
            return
        # An untouched field: refresh "last seen" and ask nobody.
        digest = hashlib.sha256(
            repr((got.app, route, excerpt)).encode("utf-8", "replace")).digest()
        now = self._clock()
        if (self._last_read is not None and self._last_read[0] == digest
                and self._store.get(now=now, expiry_secs=config.ACTIVITY_EXPIRY_SECS)):
            logger.info("[ACTIVITY] %s: unchanged", got.app)
            self._store.update(self._last_read[1], now=now,
                               expiry_secs=config.ACTIVITY_EXPIRY_SECS)
            return
        self._last_call = now
        raw = self._ask(excerpt, got.app, route=route)
        # The user may have switched it off while the model was answering.
        if not config.ACTIVITY_ENABLED or _route(got.app, got.window_app) != route:
            return
        reading = parse_reading(got.app, raw,
                                min_confidence=config.ACTIVITY_MIN_CONFIDENCE)
        # Never the text, the topic or the guess: only how far it got.
        outcome = (f"stored {reading.activity}" if reading
                   else "unusable reply" if raw else "no reply")
        logger.info("[ACTIVITY] %s (%s, %d chars): %s",
                    got.app, route, len(excerpt), outcome)
        if reading:
            self._last_read = (digest, reading)
        self._store.update(reading, now=self._clock(),
                           expiry_secs=config.ACTIVITY_EXPIRY_SECS)

    # ─── Lifecycle ───────────────────────────────────────────────────────

    def _on_bus_event(self, event: dict) -> None:
        if event.get("event_type") == "window_focus":
            self.note_focus_change()

    def start(self, *, bus, listener_factory: Callable | None = None) -> None:
        if listener_factory is None:
            from pynput import keyboard
            listener_factory = keyboard.Listener

        self._listener = listener_factory(on_press=_key_callback(self.note_key))
        self._listener.daemon = True
        self._listener.start()
        self._bus = bus
        bus.add_event_listener(self._on_bus_event)
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="activity-watcher",
                                        daemon=True)
        self._thread.start()
        logger.info("[ACTIVITY] watching")

    def _run(self) -> None:
        while not self._stop.wait(_TICK_SECS):
            self.tick()

    def stop(self) -> None:
        global _running
        if _running is self:
            _running = None
        self._stop.set()
        self._held = False
        if self._listener is not None:
            self._listener.stop()
            self._listener = None
        if self._bus is not None:
            self._bus.remove_event_listener(self._on_bus_event)
            self._bus = None
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None
        self._store.clear()


# ─── Wiring ──────────────────────────────────────────────────────────────────

# The watcher `start_if_enabled` started, until it stops. What the provider
# reads the keyboard clock from.
_running = None


class ActivityProvider:
    """The summary as `brain.world` reads it."""

    def snapshot(self):
        return activity_store.get(now=time.monotonic(),
                                  expiry_secs=config.ACTIVITY_EXPIRY_SECS)

    def seconds_since_input(self) -> float | None:
        """The running watcher's keyboard clock; `None` when none is running."""
        fn = getattr(_running, "seconds_since_input", None)
        return fn() if fn is not None else None


def start_if_enabled(bus, *, factory: Callable = ActivityWatcher):
    """A running watcher, or `None` when the feature is off or cannot start."""
    global _running
    if not config.ACTIVITY_ENABLED:
        return None
    try:
        watcher = factory(activity_store)
        watcher.start(bus=bus)
    except Exception as e:  # noqa: BLE001 -- optional; never stops startup
        logger.warning("[ACTIVITY] could not start: %s", e)
        return None
    _running = watcher
    return watcher
