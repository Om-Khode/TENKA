# assistant/notch_control.py
"""What the notch sends back, turned into what the main process does.

`overlay_manager` calls `NotchControl.handle` on its reader thread with each
message the child sends (`io/overlay/ipc.py`, `FROM_OVERLAY`). Nothing here
blocks that thread: a queue put, an abort request, or a hand-off to the
asyncio loop.

- **Typed text is local input.** `chat` enqueues `("chat", text)` on
  `_input_queue`: the existing source, the existing gates, the existing
  ownership check for a confirmation. No new source and no new entry point.
- **A confirm card answers only itself.** A `chat` that carries a `card_id`
  is a card button. It goes through only if that card is open now and the
  text is one of the answers the card offered -- the same text the keyboard
  would send. A stale card id is ignored.
- **While TENKA acts on the desktop, only `stop` goes through.** Checked here,
  not only in the notch, and checked again on the loop for anything the loop
  runs. `ready` is not input -- it asks for the settings rows -- and is still
  answered.
- **`mic` is push-to-talk** through `on_mic`, which `main.py` points at the
  same start and stop Unity's button drives.
- **Settings are saved for the person at this machine.** `QuickSettings`
  writes `local_only` keys and checks no authority itself; this is the only
  caller that may hand it what the notch sends. After a save, and on `ready`,
  the notch is sent the rows and its own `prefs`.
- **The child is untrusted.** Types and sizes are checked; anything unknown
  or malformed is dropped. **No message body is ever logged** -- a log line
  names a type, never a value.
"""
from __future__ import annotations

import asyncio
import logging
import math
import re
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from . import config
from .core.abort import abort
from .io.overlay.ipc import FROM_OVERLAY
from .io.ui_bus import ui_bus

if TYPE_CHECKING:
    import queue

    from .quick_settings import QuickSettings

logger = logging.getLogger("notch_control")

# The existing local source. Not a new one: see `main._LOCAL_SOURCES`.
_CHAT_SOURCE = "chat"

MAX_CHAT_CHARS = 4000
MAX_KEY_CHARS = 64
MAX_VALUE_CHARS = 256
MAX_CARD_ID_CHARS = 128

# ─── Notch position ─────────────────────────────────────────────────────────
# Stored in `notch_position` as a preset name or, once dragged, as "x,y" in
# virtual-screen pixels (negative on a monitor left of or above the primary).
# Windows keeps window coordinates within a signed 16-bit range.

POSITION_PRESETS: tuple[str, ...] = ("top_left", "top_center", "top_right")
DEFAULT_POSITION = "top_center"
_COORD_LIMIT = 32767
_DRAGGED = re.compile(r"(-?\d{1,5}),(-?\d{1,5})")


def _coord_ok(v: object) -> bool:
    return (type(v) is int) and -_COORD_LIMIT <= v <= _COORD_LIMIT


def is_dragged_position(value: object) -> bool:
    """Is `value` a stored dragged position ("x,y", both in range)?"""
    if not isinstance(value, str):
        return False
    m = _DRAGGED.fullmatch(value)
    return bool(m) and all(_coord_ok(int(g)) for g in m.groups())


def position_to_stored(value: object) -> "str | None":
    """What the notch sent for `set_position`, as `notch_position` stores it.

    A preset name, or `{"x": int, "y": int}`. Anything else is `None`."""
    if isinstance(value, str):
        return value if value in POSITION_PRESETS else None
    if isinstance(value, dict) and set(value) == {"x", "y"}:
        x, y = value["x"], value["y"]
        if _coord_ok(x) and _coord_ok(y):
            return f"{x},{y}"
    return None


def position_pref(stored: object) -> "str | dict":
    """The stored position as the notch is told it: a preset name or
    `{"x", "y"}`. Something unreadable is the default preset."""
    if isinstance(stored, str):
        if stored in POSITION_PRESETS:
            return stored
        if is_dragged_position(stored):
            x, y = stored.split(",")
            return {"x": int(x), "y": int(y)}
    return DEFAULT_POSITION


def current_prefs() -> dict:
    """The notch's own preferences, as a `prefs` message."""
    return {"type": "prefs",
            "position": position_pref(config.NOTCH_POSITION),
            "autohide": bool(config.NOTCH_AUTOHIDE)}


def _scalar_ok(value: object) -> bool:
    """A value a setting can hold: bool, finite number, or a short string."""
    if isinstance(value, bool):
        return True
    if isinstance(value, int):
        return abs(value) <= 2**53
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, str):
        return len(value) <= MAX_VALUE_CHARS
    return False


def _name(kind: object) -> str:
    """A message type fit for a log line: only one the protocol defines."""
    return kind if isinstance(kind, str) and kind in FROM_OVERLAY else "unknown"


def _default_send(event: dict) -> None:
    from .overlay_manager import overlay_manager
    overlay_manager.send(event)


class NotchControl:
    def __init__(self, input_queue: "queue.Queue", loop: asyncio.AbstractEventLoop,
                 on_mic: Callable[[bool], Awaitable[None]],
                 settings: "QuickSettings", *,
                 send: "Callable[[dict], None] | None" = None) -> None:
        self._queue = input_queue
        self._loop = loop
        self._on_mic = on_mic
        self._settings = settings
        self._send = send or _default_send

    # ─── Entry ───────────────────────────────────────────────────────────────

    def handle(self, message: dict) -> None:
        """One message from the notch. Thread-safe; never blocks, never raises."""
        kind = message.get("type") if isinstance(message, dict) else None
        try:
            self._dispatch(kind, message)
        except Exception as e:
            logger.warning("[notch] %s handling raised %s", _name(kind),
                           type(e).__name__)

    def _dispatch(self, kind: object, message: dict) -> None:
        if kind == "stop":
            abort.request_abort("notch")
            return
        if kind == "ready":
            self._on_loop(self._push_settings)
            return
        if ui_bus.is_acting():
            logger.info("[notch] %s dropped: TENKA is acting", _name(kind))
            return
        if kind == "chat":
            self._chat(message)
        elif kind == "mic":
            on = message.get("on")
            if isinstance(on, bool):
                self._mic(on)
        elif kind == "set":
            key, value = message.get("key"), message.get("value")
            if (isinstance(key, str) and 0 < len(key) <= MAX_KEY_CHARS
                    and _scalar_ok(value)):
                self._on_loop(self._save, key, value)
            else:
                logger.warning("[notch] malformed set dropped")
        elif kind == "set_position":
            stored = position_to_stored(message.get("value"))
            if stored is None:
                logger.warning("[notch] malformed set_position dropped")
                return
            self._on_loop(self._save, "notch_position", stored)
        else:
            # card_done, secret_input, open_settings: not handled yet.
            logger.debug("[notch] %s ignored", _name(kind))

    # ─── Chat ────────────────────────────────────────────────────────────────

    def _chat(self, message: dict) -> None:
        text = message.get("text")
        if not isinstance(text, str) or len(text) > MAX_CHAT_CHARS:
            logger.warning("[notch] malformed chat dropped")
            return
        text = text.strip()
        if not text:
            return
        if "card_id" in message:
            card_id = message["card_id"]
            if not (isinstance(card_id, str) and len(card_id) <= MAX_CARD_ID_CHARS):
                logger.warning("[notch] malformed card answer dropped")
                return
            answers = ui_bus.confirm_answers(card_id)
            if answers is None or text not in answers:
                logger.info("[notch] answer to a card that is not open dropped")
                return
        self._queue.put((_CHAT_SOURCE, text))

    # ─── Mic ─────────────────────────────────────────────────────────────────

    def _mic(self, on: bool) -> None:
        async def run() -> None:
            if ui_bus.is_acting():
                logger.info("[notch] mic dropped: TENKA is acting")
                return
            await self._on_mic(on)

        try:
            fut = asyncio.run_coroutine_threadsafe(run(), self._loop)
        except RuntimeError:
            logger.warning("[notch] mic dropped: loop not running")
            return
        fut.add_done_callback(_log_failure)

    # ─── Settings (on the loop) ──────────────────────────────────────────────

    def _on_loop(self, fn: Callable[..., None], *args: Any) -> None:
        try:
            self._loop.call_soon_threadsafe(self._guarded, fn, *args)
        except RuntimeError:
            logger.warning("[notch] loop not running")

    def _guarded(self, fn: Callable[..., None], *args: Any) -> None:
        try:
            fn(*args)
        except Exception as e:
            logger.warning("[notch] %s raised %s", getattr(fn, "__name__", "?"),
                           type(e).__name__)

    def _save(self, key: str, value: Any) -> None:
        if ui_bus.is_acting():
            # Checked again here: the lock may have come on since `handle`.
            logger.info("[notch] set dropped: TENKA is acting")
            return
        result = self._settings.save(key, value)
        self._send({"type": "save_result", "key": key,
                    "saved": bool(result.get("saved")),
                    "reason": str(result.get("reason", "")),
                    "needs_restart": bool(result.get("needs_restart"))})
        self._push_settings()

    def _push_settings(self) -> None:
        self._send({"type": "settings", "rows": self._settings.rows()})
        self._send(current_prefs())


def _log_failure(fut: "asyncio.Future") -> None:
    if fut.cancelled():
        return
    e = fut.exception()
    if e is not None:
        logger.warning("[notch] mic raised %s", type(e).__name__)
