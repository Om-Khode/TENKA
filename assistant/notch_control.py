# assistant/notch_control.py
"""What the notch sends back, turned into what the main process does.

`overlay_manager` calls `NotchControl.handle` on its reader thread with each
message the child sends (`io/overlay/ipc.py`, `FROM_OVERLAY`). Nothing here
blocks that thread: an abort request or a hand-off to the asyncio loop.

- **Typed text is local input.** `chat` enqueues `("chat", text)` on
  `_input_queue`: the existing source, the existing gates, the existing
  ownership check for a confirmation. No new source and no new entry point.
- **A card button answers only its own question.** A `chat` that carries a
  `card_id` is a card button. It is enqueued only if that card is on screen
  at that moment and the text is one of the answers it offered -- the same
  text the keyboard would send. A card id names one arming of a question
  (`pending.PendingState.card_id`), so a button on a card that was replaced,
  closed or expired is ignored. **Limitation:** the check is made when the
  answer is enqueued. If the question is replaced between then and the turn
  that reads it, the text answers the new question -- exactly as the same
  word typed at the console would, and still through the ownership check.
- **A private card answers only its own question.** `card_done` on an open
  `secret` card sends that card's `done_text` as local chat (the recovery
  key's Done says "saved it", as the keyboard would) or, with none, closes
  the card. `secret_input` on an open `ask_secret` card sends the typed or
  loaded secret as local chat, where the question's `sensitive_input` masks
  it. A card that closed, expired or was replaced takes nothing. An answer
  the full input queue cannot take is answered `card_refused`, so the card
  can say to try again.
- **While TENKA acts on the desktop, only `stop` goes through.** Checked on
  the reader thread and again on the loop, for chat, mic and settings alike.
  `ready` is not input -- it asks for the settings rows -- and is answered.
- **Stop latches the abort only while something will read it:** while
  acting, or while a task is registered with the controller (a web search
  or a page fetch, which do not hold the lock). Otherwise it still stops
  speech and shows Stopped (`abort.interrupt`); a latched flag would be read
  by the next task that checks it. A stop or a child's death cancels a mic
  press that arrived before it, even if the loop has not started it yet.
  Mic-off is never rate limited; a drop is logged once per burst.
- **`mic` is push-to-talk** through `on_mic`, which `main.py` points at the
  same start and stop Unity's button drives. **The microphone never stays
  open on the notch's account:** a recording the notch started is discarded,
  with no transcription and no turn, on `stop`, on mic-off while acting, and
  when the child dies or is replaced (`child_gone`). A recording somebody
  else started is left alone. Whether the mic is really recording reaches
  the notch as `mic_state` from `ui_bus`, published by the recorder itself.
- **Settings are saved for the person at this machine.** `QuickSettings`
  writes `local_only` keys and checks no authority itself; this is the only
  caller that may hand it what the notch sends. After a save, and on `ready`,
  the notch is sent the rows and its own `prefs`; so it is on
  `want_settings` (the tab opened) and, from `watch()` while a notch is
  ready, whenever either changed some other way (`/set`, Studio, voice). A
  `save_result` echoes the `seq` its `set` carried, so the notch can tell
  answers apart.
- **All settings opens Studio, or says how.** `open_settings` opens, in the
  default browser (`open_url`, off the loop), the loopback address the
  Studio daemon really bound -- only while its task is serving and it has
  pages to serve (`studio_status`). Otherwise nothing is opened and the
  notch is told the steps: turn it on, restart, connect. **No credential
  ever rides along**: the address is the bare loopback root, and the text
  points at the private card and `/studio pair` rather than carrying a
  token or a code.
- **The child is untrusted.** Types and sizes are checked; anything unknown
  or malformed is dropped. Each kind of message is rate limited, at most
  `MAX_LOOP_BACKLOG` hand-offs wait on the loop, and typed text is refused
  while `MAX_QUEUED_TURNS` items already wait on the input queue. **No
  message body is ever logged** -- a log line names a type, never a value.
"""
from __future__ import annotations

import asyncio
import logging
import math
import re
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from . import attachment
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

# ─── Flood limits ───────────────────────────────────────────────────────────
MAX_LOOP_BACKLOG = 32     # hand-offs to the loop not yet run
MAX_QUEUED_TURNS = 8      # input-queue items past which typed text is refused
# kind -> (per second, burst). Generous for a person, tight for a loop.
RATE_LIMITS: dict[str, tuple[float, int]] = {
    "chat": (2.0, 5),
    "mic": (4.0, 6),
    "set": (10.0, 20),          # a dragged slider; `set_position` shares it
    "stop": (5.0, 10),
    "ready": (1.0, 3),
    "card_done": (1.0, 3),
    "secret_input": (1.0, 3),
    "open_settings": (0.5, 2),
    "want_settings": (1.0, 3),
    "attach": (1.0, 3),
    "grab": (1.0, 3),
    "detach": (3.0, 6),
}
WATCH_SECS = 3.0          # how often rows and prefs are compared for outside changes
_BUCKET_OF = {"set_position": "set"}


class _Bucket:
    def __init__(self, rate: float, burst: int) -> None:
        self.rate, self.burst = rate, burst
        self.tokens = float(burst)
        self.at = time.monotonic()

    def take(self) -> bool:
        now = time.monotonic()
        self.tokens = min(self.burst, self.tokens + (now - self.at) * self.rate)
        self.at = now
        if self.tokens < 1.0:
            return False
        self.tokens -= 1.0
        return True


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


# ─── Studio hand-off ────────────────────────────────────────────────────────

@dataclass(frozen=True)
class StudioStatus:
    """A Studio daemon that is serving now: where (the port it bound), and
    whether it has a Studio build to show."""
    url: str
    pages: bool


def studio_url(port: int) -> str:
    """Where the Studio daemon serves its pages: loopback, nothing else."""
    return f"http://127.0.0.1:{int(port)}/"


def studio_steps(enabled: bool, url: str) -> str:
    """What to do when Studio is not serving. `enabled`: switched on, but
    not running (it starts only with TENKA, and may have failed to)."""
    if enabled:
        return ("Studio is switched on but not running. It starts with TENKA: "
                "restart TENKA, then press All settings again. If it still "
                "does not open, TENKA's log says why it did not start.")
    return ("Studio is off. To use it:\n"
            "1. Type /set studio_api_enabled true in the chat.\n"
            "2. Restart TENKA.\n"
            "3. Press All settings again to open it in your browser.\n"
            "The first time, Studio asks this browser to connect. If nothing "
            "was paired before, TENKA shows a device token for that once, on "
            "a private card here. Otherwise, or if you no longer have it, "
            f"type /studio pair and enter the code at {url}pair.")


def studio_no_pages(url: str) -> str:
    return (f"Studio's server is running at {url}, but it has no Studio pages "
            "to show. TENKA's log says how to add them.")


def studio_opened(opened: bool, url: str) -> str:
    if opened:
        return (f"Opened Studio in your browser at {url}. If it asks to "
                f"connect, type /studio pair and enter the code at {url}pair.")
    return f"Couldn't open a browser. Studio is at {url}."


def _open_in_browser(url: str) -> bool:
    import webbrowser
    return bool(webbrowser.open(url))


def _in_thread(fn: Callable[[], None]) -> None:
    threading.Thread(target=fn, daemon=True, name="notch-open-studio").start()


def _default_send(event: dict) -> None:
    from .overlay_manager import overlay_manager
    overlay_manager.send(event)


def _default_child_ready() -> bool:
    from .overlay_manager import overlay_manager
    return overlay_manager.is_ready()


class NotchControl:
    """`recording_session()` names the recording in progress (`None` if
    none); `discard_recording(session)` stops that one recording without
    transcribing it, and does nothing if another is running by then."""

    def __init__(self, input_queue: "queue.Queue", loop: asyncio.AbstractEventLoop,
                 on_mic: Callable[[bool], Awaitable[None]],
                 settings: "QuickSettings", *,
                 send: "Callable[[dict], None] | None" = None,
                 recording_session: "Callable[[], int | None] | None" = None,
                 discard_recording: "Callable[[int], None] | None" = None,
                 studio_status: "Callable[[], StudioStatus | None] | None" = None,
                 open_url: "Callable[[str], bool] | None" = None,
                 run_blocking: "Callable[[Callable[[], None]], None] | None" = None,
                 child_ready: "Callable[[], bool] | None" = None,
                 ) -> None:
        self._queue = input_queue
        self._loop = loop
        self._on_mic = on_mic
        self._settings = settings
        self._send = send or _default_send
        # Whether a notch is up to be sent anything; `watch` waits for one.
        self._child_ready = child_ready or _default_child_ready
        self._recording_session = recording_session or (lambda: None)
        self._discard_recording = discard_recording or (lambda session: None)
        # The Studio daemon serving now, or None. Unknown is "no": the steps
        # are shown and nothing is opened.
        self._studio_status = studio_status or (lambda: None)
        self._last_pushed: "tuple | None" = None   # (rows, prefs) last sent
        self._open_url = open_url or _open_in_browser
        self._run_blocking = run_blocking or _in_thread
        # The recording the notch's mic button started, if still ours.
        # Read and written on the loop only.
        self._notch_session: "int | None" = None
        # Bumped (under `_lock`) the moment a discard is *asked for*, on
        # whichever thread asks. A mic press snapshots it when it arrives, so
        # a stop or a child death that arrives after the press cancels the
        # recording that press starts, however the loop orders the two.
        self._discard_requests = 0
        self._lock = threading.Lock()
        self._backlog = 0
        self._buckets = {k: _Bucket(*v) for k, v in RATE_LIMITS.items()}
        # Drop reasons already logged in the current burst; cleared when the
        # same kind of thing next goes through, so a flood logs once.
        self._dropping: set[str] = set()

    # ─── Entry ───────────────────────────────────────────────────────────────

    def handle(self, message: dict) -> None:
        """One message from the notch. Thread-safe; never blocks, never raises."""
        kind = message.get("type") if isinstance(message, dict) else None
        try:
            self._dispatch(kind, message)
        except Exception as e:
            logger.warning("[notch] %s handling raised %s", _name(kind),
                           type(e).__name__)

    def child_gone(self) -> None:
        """The notch process died or is being replaced: whatever recording it
        started is discarded, and so is what it had attached (its chip went with
        it). Thread-safe; for `overlay_manager.set_on_gone`."""
        self._request_discard()
        attachment.clear()

    def _request_discard(self) -> None:
        with self._lock:
            self._discard_requests += 1
        self._on_loop(self._discard_notch_recording, bounded=False)

    def _note_drop(self, reason: str, message: str, *args: Any) -> None:
        """Log a drop once per burst of the same reason."""
        with self._lock:
            if reason in self._dropping:
                return
            self._dropping.add(reason)
        logger.warning(message, *args)

    def _note_pass(self, reason: str) -> None:
        with self._lock:
            self._dropping.discard(reason)

    def _allowed(self, kind: str, message: dict) -> bool:
        if kind == "mic" and message.get("on") is False:
            return True   # never limited: the mic must be able to close
        name = _BUCKET_OF.get(kind, kind)
        bucket = self._buckets.get(name)
        if bucket is None:
            return True
        with self._lock:
            ok = bucket.take()
        if ok:
            self._note_pass(f"rate:{name}")
        else:
            self._note_drop(f"rate:{name}", "[notch] %s dropped: too many "
                            "(logged once per burst)", _name(kind))
        return ok

    def _dispatch(self, kind: object, message: dict) -> None:
        if not isinstance(kind, str) or kind not in FROM_OVERLAY:
            logger.debug("[notch] %s ignored", _name(kind))
            return
        if not self._allowed(kind, message):
            return
        if kind == "stop":
            self._stop()
            return
        if kind in ("ready", "want_settings"):
            # Not input: it asks for the rows. Answered while acting too.
            self._on_loop(self._push_settings)
            return
        if kind == "detach":
            attachment.clear()
            self._chip(attachment.Status("none"))
            return
        if kind in ("attach", "grab") and ui_bus.is_acting():
            # Said, not dropped: the chip must not look accepted.
            busy = "I'm busy. Try again when I've finished."
            held = attachment.status()
            if held is None:
                self._chip(attachment.Status("failed", "", busy))
            else:
                # The earlier one is still attached: say so, and why not this.
                self._chip(held)
                self._send({"type": "notice", "kind": "attention",
                            "title": "Not attached", "body": busy})
            return
        if kind == "mic" and message.get("on") is False and ui_bus.is_acting():
            # Not dropped like other input: the mic must not stay open.
            self._request_discard()
            return
        if ui_bus.is_acting():
            logger.info("[notch] %s dropped: TENKA is acting", kind)
            return
        if kind == "chat":
            self._chat(message)
        elif kind in ("attach", "grab"):
            self._attach(kind, message)
        elif kind == "mic":
            on = message.get("on")
            if isinstance(on, bool):
                self._mic(on)
        elif kind == "set":
            key, value = message.get("key"), message.get("value")
            seq = message.get("seq")
            seq = seq if type(seq) is int and 0 <= seq < 2**53 else None
            if (isinstance(key, str) and 0 < len(key) <= MAX_KEY_CHARS
                    and _scalar_ok(value)):
                self._on_loop(self._save, key, value, seq)
            else:
                logger.warning("[notch] malformed set dropped")
        elif kind == "set_position":
            stored = position_to_stored(message.get("value"))
            if stored is None:
                logger.warning("[notch] malformed set_position dropped")
                return
            self._on_loop(self._save, "notch_position", stored)
        elif kind in ("card_done", "secret_input"):
            self._private(kind, message)
        elif kind == "open_settings":
            self._on_loop(self._open_settings)
        else:
            logger.debug("[notch] %s ignored", kind)

    # ─── Attachments ─────────────────────────────────────────────────────────

    def _chip(self, status: "attachment.Status") -> None:
        self._send({"type": "attachment", "state": status.state,
                    "name": status.name, "note": status.note})

    def _attach(self, kind: str, message: dict) -> None:
        if kind == "attach":
            path = message.get("path")
            if not (isinstance(path, str) and 0 < len(path) <= 4096):
                logger.warning("[notch] malformed attach dropped")
                return
            load, args = attachment.load_file, (path,)
        else:
            args = tuple(message.get(k) for k in ("left", "top", "width", "height"))
            if not all(type(v) is int and abs(v) < 1_000_000 for v in args):
                logger.warning("[notch] malformed grab dropped")
                return
            load = attachment.grab
        item = attachment.begin()
        self._chip(attachment.Status("preparing"))

        def _work() -> None:
            status = load(*args, item=item)
            if status is not None:
                self._chip(status)

        self._run_blocking(_work)

    # ─── Private cards ───────────────────────────────────────────────────────

    def _private(self, kind: str, message: dict) -> None:
        card_id = message.get("card_id")
        if not (isinstance(card_id, str) and 0 < len(card_id) <= MAX_CARD_ID_CHARS):
            logger.warning("[notch] malformed %s dropped", kind)
            return
        if kind == "card_done":
            self._on_loop(self._card_done, card_id)
            return
        text = message.get("text")
        if not isinstance(text, str) or len(text) > MAX_CHAT_CHARS:
            logger.warning("[notch] malformed secret_input dropped")
            return
        text = text.strip()
        if text:
            self._on_loop(self._secret_input, card_id, text)

    def _card_done(self, card_id: str) -> None:
        """Done on a secret card. A card that belongs to a question answers
        it with the card's `done_text`, as the keyboard would, and the
        question's handler closes the card; any other card just closes."""
        if ui_bus.is_acting():
            logger.info("[notch] card_done dropped: TENKA is acting")
            return
        card = ui_bus.private_card(card_id)
        if card is None or card["type"] != "secret":
            logger.info("[notch] done on a card that is not open dropped")
            return
        if card["done_text"]:
            if not self._put_chat(card["done_text"]):
                self._refuse_card(card_id)
        else:
            ui_bus.close_card(card_id, "done")

    def _secret_input(self, card_id: str, text: str) -> None:
        """A secret typed or loaded into a hidden input: the answer to the
        question that asked for it, as local chat. Masked from there on by
        that question's `sensitive_input`."""
        if ui_bus.is_acting():
            logger.info("[notch] secret_input dropped: TENKA is acting")
            return
        card = ui_bus.private_card(card_id)
        if card is None or card["type"] != "ask_secret":
            logger.info("[notch] secret_input for a card that is not open dropped")
            return
        if not self._put_chat(text):
            self._refuse_card(card_id)

    def _refuse_card(self, card_id: str) -> None:
        """The card's answer was not taken (the input queue is full): say so,
        so the card can be used again rather than wait for nothing."""
        self._send({"type": "card_refused", "card_id": card_id})

    # ─── Stop ────────────────────────────────────────────────────────────────

    def _stop(self) -> None:
        # Latched when something can read the flag: a desktop action, or a
        # task registered with the controller that does not hold the lock
        # (a web search, a page fetch). Otherwise the next task would read it.
        if ui_bus.is_acting() or abort.has_tasks():
            abort.request_abort("notch")
        else:
            abort.interrupt("notch")
        self._request_discard()

    # ─── Chat ────────────────────────────────────────────────────────────────

    def _chat(self, message: dict) -> None:
        text = message.get("text")
        if not isinstance(text, str) or len(text) > MAX_CHAT_CHARS:
            logger.warning("[notch] malformed chat dropped")
            return
        text = text.strip()
        if not text:
            return
        card_id = None
        if "card_id" in message:
            card_id = message["card_id"]
            if not (isinstance(card_id, str) and len(card_id) <= MAX_CARD_ID_CHARS):
                logger.warning("[notch] malformed card answer dropped")
                return
        self._on_loop(self._enqueue_chat, text, card_id)

    def _enqueue_chat(self, text: str, card_id: "str | None") -> None:
        # On the loop. The lock and the card are checked here, as close to
        # the enqueue as this side can get.
        if ui_bus.is_acting():
            logger.info("[notch] chat dropped: TENKA is acting")
            return
        if card_id is not None:
            answers = ui_bus.confirm_answers(card_id)
            if answers is None or text not in answers:
                logger.info("[notch] answer to a card that is not open dropped")
                return
        self._put_chat(text)

    def _put_chat(self, text: str) -> bool:
        """Enqueue `text` as local chat. False if the queue is full."""
        if self._queue.qsize() >= MAX_QUEUED_TURNS:
            self._note_drop("queue", "[notch] chat dropped: input queue is "
                            "full (logged once per burst)")
            return False
        self._note_pass("queue")
        self._queue.put((_CHAT_SOURCE, attachment.NotchText(text)))
        return True

    # ─── Mic ─────────────────────────────────────────────────────────────────

    def _mic(self, on: bool) -> None:
        # Taken here, on arrival, not inside `run`: a stop handled after this
        # press but run by the loop before it must still cancel it.
        with self._lock:
            requests = self._discard_requests

        def cancelled() -> bool:
            with self._lock:
                return self._discard_requests != requests

        async def run() -> None:
            if ui_bus.is_acting():
                logger.info("[notch] mic dropped: TENKA is acting")
                if not on:
                    self._discard_notch_recording()
                return
            if on:
                if cancelled():
                    logger.info("[notch] mic start cancelled by a stop")
                    return
                before = self._recording_session()
                await self._on_mic(True)
                after = self._recording_session()
                if after is not None and after != before:
                    self._notch_session = after
                    if cancelled():
                        self._discard_notch_recording()
            else:
                # Handed to the pipeline: no longer ours to discard.
                self._notch_session = None
                await self._on_mic(False)

        try:
            fut = asyncio.run_coroutine_threadsafe(run(), self._loop)
        except RuntimeError:
            logger.warning("[notch] mic dropped: loop not running")
            return
        fut.add_done_callback(_log_failure)

    def _discard_notch_recording(self) -> None:
        session, self._notch_session = self._notch_session, None
        if session is not None:
            self._discard_recording(session)

    # ─── Settings (on the loop) ──────────────────────────────────────────────

    def _on_loop(self, fn: Callable[..., None], *args: Any,
                 bounded: bool = True) -> None:
        with self._lock:
            full = bounded and self._backlog >= MAX_LOOP_BACKLOG
            if not full:
                self._backlog += 1
        if full:
            self._note_drop("backlog", "[notch] dropped: the loop is behind "
                            "(logged once per burst)")
            return
        if bounded:
            self._note_pass("backlog")
        try:
            self._loop.call_soon_threadsafe(self._guarded, fn, *args)
        except RuntimeError:
            with self._lock:
                self._backlog -= 1
            logger.warning("[notch] loop not running")

    def _guarded(self, fn: Callable[..., None], *args: Any) -> None:
        with self._lock:
            self._backlog -= 1
        try:
            fn(*args)
        except Exception as e:
            logger.warning("[notch] %s raised %s", getattr(fn, "__name__", "?"),
                           type(e).__name__)

    def _save(self, key: str, value: Any, seq: "int | None" = None) -> None:
        if ui_bus.is_acting():
            # Checked again here: the lock may have come on since `handle`.
            logger.info("[notch] set dropped: TENKA is acting")
            return
        result = self._settings.save(key, value)
        answer = {"type": "save_result", "key": key,
                  "saved": bool(result.get("saved")),
                  "reason": str(result.get("reason", "")),
                  "needs_restart": bool(result.get("needs_restart"))}
        if seq is not None:
            answer["seq"] = seq
        self._send(answer)
        self._push_settings()

    def _open_settings(self) -> None:
        """All settings: Studio in the browser if it is serving, else the
        steps. The browser is started off the loop."""
        if ui_bus.is_acting():
            logger.info("[notch] open_settings dropped: TENKA is acting")
            return
        try:
            status = self._studio_status()
        except Exception as e:
            logger.warning("[notch] reading Studio's state raised %s", type(e).__name__)
            status = None
        if status is None:
            self._send({"type": "open_settings_result", "opened": False,
                        "text": studio_steps(bool(config.STUDIO_API_ENABLED),
                                             studio_url(config.STUDIO_API_PORT))})
            return
        url = status.url
        if not status.pages:
            self._send({"type": "open_settings_result", "opened": False,
                        "text": studio_no_pages(url)})
            return

        def open_it() -> None:
            try:
                opened = bool(self._open_url(url))
            except Exception as e:
                logger.warning("[notch] opening Studio raised %s", type(e).__name__)
                opened = False
            logger.info("[notch] Studio %s", "opened" if opened else "not opened")
            self._send({"type": "open_settings_result", "opened": opened,
                        "text": studio_opened(opened, url)})

        self._run_blocking(open_it)

    def _push_settings(self) -> None:
        rows, prefs = self._settings.rows(), current_prefs()
        self._last_pushed = (rows, prefs)
        self._send({"type": "settings", "rows": rows})
        self._send(prefs)

    # ─── Changes made elsewhere ──────────────────────────────────────────────

    def watch(self) -> None:
        """Every `WATCH_SECS`, on the loop: send the rows and prefs again if
        they changed since last sent (a `/set`, a Studio save, voice). Call
        once, on the loop, after the notch is started. Skipped while no notch
        is ready: nothing would be delivered, and `ready` sends them anyway."""
        try:
            if self._last_pushed is not None and self._child_ready():
                if (self._settings.rows(), current_prefs()) != self._last_pushed:
                    self._push_settings()
        except Exception as e:
            logger.warning("[notch] settings watch raised %s", type(e).__name__)
        self._loop.call_later(WATCH_SECS, self.watch)


def _log_failure(fut: "asyncio.Future") -> None:
    if fut.cancelled():
        return
    e = fut.exception()
    if e is not None:
        logger.warning("[notch] mic raised %s", type(e).__name__)
