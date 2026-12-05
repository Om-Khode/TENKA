# assistant/io/overlay/bridge.py
"""The notch's model: protocol events in, QML properties out.

`NotchBridge.apply(event)` takes one parsed `TO_OVERLAY` event (`ipc.py`) and
updates the state QML binds to. What the person does in the notch goes back
out through the `outbound` signal as a `FROM_OVERLAY` dict; `__main__` writes
it to the pipe.

Rules this class holds, rather than the QML that calls it:

- **While TENKA acts on the desktop, only Stop leaves.** Every outbound
  message passes `_emit`, which refuses all but `stop` (and a mic-off, so a
  microphone can always be closed) while locked. The main process checks
  again; this is the notch keeping its side of the rule. The lock also
  collapses the notch and gives up the keyboard.
- **A secret is never chat.** `secret` and `ask_secret` are held apart from
  the messages and cards QML reads; their bodies are never exposed here.
  Private cards are drawn by Task 7.
- **No setting names.** Settings rows and notch preferences arrive as data
  (`settings`, `prefs`); nothing here knows which keys exist.
- **One event, shown once.** A notice and a reply carrying the same text
  within `DEDUPE_SECS` become one chat row and one card.
- **Bounded.** The chat history keeps `MAX_MESSAGES` rows.
- **Nothing is logged.** No message body is ever printed.
"""
from __future__ import annotations

import time
from collections import OrderedDict

from PySide6.QtCore import (QAbstractListModel, QByteArray, QModelIndex,
                            QObject, Qt, QTimer, Property, Signal, Slot)

MAX_MESSAGES = 200
DEDUPE_SECS = 30.0
FLASH_MS = 1200            # Done / Stopped are shown this long
VOICE_HOLD_MS = 4000       # a spoken exchange stays on screen after it ends
NOTICE_HOLD_MS = 8000      # a reminder or "done" card stays this long
SET_DEBOUNCE_MS = 150      # a dragged slider sends at most this often

# Status phase -> (what the notch shows, its label). Unknown phases are work.
PHASES: dict[str, tuple[str, str]] = {
    "IDLE": ("ready", "Ready"),
    "LISTENING": ("listening", "Listening"),
    "THINKING": ("thinking", "Thinking"),
    "PLANNING": ("thinking", "Planning"),
    "READING": ("working", "Reading screen"),
    "VISION": ("working", "Looking"),
    "CLICKING": ("working", "Clicking"),
    "TYPING": ("working", "Typing"),
    "BROWSING": ("working", "Browsing"),
    "HEALING": ("working", "Retrying"),
    "SPEAKING": ("speaking", "Speaking"),
    "DONE": ("done", "Done"),
    "STOPPED": ("stopped", "Stopped"),
}
_UNKNOWN_PHASE = ("working", "Working")
# Phases after which an IDLE is shown as Done first (as the old pill did).
_SUBSTANTIVE = frozenset({"thinking", "working"})
_STICKY_CARDS = frozenset({"confirm", "attention"})


def _same_text(a: str, b: str) -> bool:
    return " ".join(a.split()).casefold() == " ".join(b.split()).casefold()


# ─── Chat history ────────────────────────────────────────────────────────────

class ChatModel(QAbstractListModel):
    """Rows: `who` is "me", "tenka" or "notice"; `title` only for notices."""

    _ROLES = ("who", "body", "title", "kind")

    def __init__(self, cap: int = MAX_MESSAGES, parent: QObject | None = None):
        super().__init__(parent)
        self._cap = cap
        self._rows: list[dict] = []

    # Qt model API
    def rowCount(self, parent=QModelIndex()) -> int:  # noqa: N802 (Qt name)
        return 0 if parent.isValid() else len(self._rows)

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid() or not 0 <= index.row() < len(self._rows):
            return None
        offset = role - Qt.UserRole - 1
        if 0 <= offset < len(self._ROLES):
            return self._rows[index.row()].get(self._ROLES[offset], "")
        return None

    def roleNames(self):  # noqa: N802 (Qt name)
        return {Qt.UserRole + 1 + i: QByteArray(name.encode())
                for i, name in enumerate(self._ROLES)}

    # Python API
    def rows(self) -> list[dict]:
        return [dict(r) for r in self._rows]

    def append(self, row: dict) -> None:
        row = {"who": "", "body": "", "title": "", "kind": "", "reply_id": "",
               "at": time.monotonic(), **row}
        n = len(self._rows)
        self.beginInsertRows(QModelIndex(), n, n)
        self._rows.append(row)
        self.endInsertRows()
        if len(self._rows) > self._cap:
            extra = len(self._rows) - self._cap
            self.beginRemoveRows(QModelIndex(), 0, extra - 1)
            del self._rows[:extra]
            self.endRemoveRows()

    def find_reply(self, reply_id: str) -> int:
        for i in range(len(self._rows) - 1, -1, -1):
            if self._rows[i]["reply_id"] == reply_id:
                return i
        return -1

    def recent(self, who: str, text: str, within: float) -> int:
        """Index of a recent row from `who` with the same text, else -1."""
        now = time.monotonic()
        for i in range(len(self._rows) - 1, -1, -1):
            row = self._rows[i]
            if now - row["at"] > within:
                break
            if row["who"] == who and _same_text(row["body"], text):
                return i
        return -1

    def update(self, i: int, **fields) -> None:
        self._rows[i].update(fields)
        idx = self.index(i, 0)
        self.dataChanged.emit(idx, idx)

    def remove(self, i: int) -> None:
        self.beginRemoveRows(QModelIndex(), i, i)
        del self._rows[i]
        self.endRemoveRows()


# ─── The bridge ──────────────────────────────────────────────────────────────

class NotchBridge(QObject):
    outbound = Signal(dict)
    focusWanted = Signal(bool)          # host gives or takes the keyboard
    dragFinished = Signal(int, int)     # host moves the window, then we save
    changed = Signal()                  # one notify for every property below

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._messages = ChatModel(parent=self)
        self._status = "IDLE"
        self._base = "ready"
        self._label = "Ready"
        self._detail = ""
        self._progress = -1
        self._flash = ""                # "done" / "stopped" while flashing
        self._was_substantive = False
        self._stopped_armed = False
        self._locked = False
        self._mic_on = False
        self._mode = "pill"             # pill | activity | expanded
        self._tab = "chat"
        self._transcript = ""
        self._reply = ""
        self._voice = False             # the activity card shows a spoken exchange
        self._cards: "OrderedDict[str, dict]" = OrderedDict()
        self._private: dict[str, dict] = {}
        self._notice_seq = 0
        self._settings: list = []
        self._last_save: dict = {}
        self._position: object = "top_center"
        self._place = "center"
        self._autohide = False
        self._reduced_motion = False
        self._focused = False
        self._pending_sets: dict[str, object] = {}

        self._flash_timer = self._single(FLASH_MS, self._end_flash)
        self._collapse_timer = self._single(VOICE_HOLD_MS, self._timed_collapse)
        self._set_timer = self._single(SET_DEBOUNCE_MS, self._flush_sets)

    def _single(self, ms: int, slot) -> QTimer:
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.setInterval(ms)
        timer.timeout.connect(slot)
        return timer

    # ─── Properties ──────────────────────────────────────────────────────────

    def _phase(self) -> str:
        if self._flash:
            return self._flash
        if self._base == "ready" and any(
                c["kind"] in _STICKY_CARDS for c in self._cards.values()):
            return "attention"
        return self._base

    def _status_text(self) -> str:
        phase = self._phase()
        if phase == "attention":
            return "Needs attention"
        if phase in ("done", "stopped") and self._flash:
            return "Done" if phase == "done" else "Stopped"
        text = self._label
        if phase == "working" and self._detail:
            text = f"{self._label} · {self._detail}"
        if phase == "working" and self._progress >= 0:
            text = f"{text} · {self._progress}%"
        return text

    def _top_card(self) -> dict:
        """Questions first, then failures, then the newest notice."""
        cards = list(self._cards.values())
        for kinds in (("confirm",), ("attention",), ("reminder", "done")):
            for card in reversed(cards):
                if card["kind"] in kinds:
                    return dict(card)
        return {}

    def _confirm_card(self) -> dict:
        for card in reversed(list(self._cards.values())):
            if card["kind"] == "confirm":
                return dict(card)
        return {}

    def _shown(self) -> bool:
        """Auto-hide: nothing to show while idle."""
        if not self._autohide or self._locked or self._mode != "pill":
            return True
        return self._phase() != "ready" or bool(self._cards)

    phase = Property(str, _phase, notify=changed)
    statusText = Property(str, _status_text, notify=changed)
    detail = Property(str, lambda self: self._detail, notify=changed)
    progress = Property(int, lambda self: self._progress, notify=changed)
    locked = Property(bool, lambda self: self._locked, notify=changed)
    micOn = Property(bool, lambda self: self._mic_on, notify=changed)
    mode = Property(str, lambda self: self._mode, notify=changed)
    tab = Property(str, lambda self: self._tab, notify=changed)
    tabs = Property("QVariantList", lambda self: ["chat"], notify=changed)
    transcript = Property(str, lambda self: self._transcript, notify=changed)
    replyText = Property(str, lambda self: self._reply, notify=changed)
    voice = Property(bool, lambda self: self._voice, notify=changed)
    card = Property("QVariantMap", _top_card, notify=changed)
    confirmCard = Property("QVariantMap", _confirm_card, notify=changed)
    cards = Property("QVariantList",
                     lambda self: [dict(c) for c in self._cards.values()],
                     notify=changed)
    privateCount = Property(int, lambda self: len(self._private), notify=changed)
    settings = Property("QVariantList", lambda self: list(self._settings),
                        notify=changed)
    lastSave = Property("QVariantMap", lambda self: dict(self._last_save),
                        notify=changed)
    position = Property("QVariant", lambda self: self._position, notify=changed)
    autohide = Property(bool, lambda self: self._autohide, notify=changed)
    shown = Property(bool, _shown, notify=changed)
    focused = Property(bool, lambda self: self._focused, notify=changed)
    messages = Property(QObject, lambda self: self._messages, constant=True)

    def _get_place(self) -> str:
        return self._place

    def _set_place(self, value: str) -> None:
        if value != self._place:
            self._place = value
            self.changed.emit()

    def _get_reduced(self) -> bool:
        return self._reduced_motion

    def _set_reduced(self, value: bool) -> None:
        if bool(value) != self._reduced_motion:
            self._reduced_motion = bool(value)
            self.changed.emit()

    place = Property(str, _get_place, _set_place, notify=changed)
    reducedMotion = Property(bool, _get_reduced, _set_reduced, notify=changed)

    # Python-side reads (tests, host)
    def chat_rows(self) -> list[dict]:
        return self._messages.rows()

    def private_cards(self) -> dict[str, dict]:
        """Task 7's seam. Never handed to QML as chat."""
        return {k: dict(v) for k, v in self._private.items()}

    # ─── Incoming ────────────────────────────────────────────────────────────

    def apply(self, event: dict) -> None:
        """One parsed `TO_OVERLAY` event. Unknown types are ignored."""
        handler = getattr(self, "_on_" + str(event.get("type")), None)
        if handler is not None:
            handler(event)
            self._settle()
            self.changed.emit()

    def _on_status(self, e: dict) -> None:
        self._status = str(e.get("phase", "IDLE"))
        base, label = PHASES.get(self._status, _UNKNOWN_PHASE)
        self._detail = str(e.get("detail") or "")
        step = e.get("step")
        self._progress = -1
        if (isinstance(step, list) and len(step) == 2
                and all(type(v) is int for v in step) and step[1] > 0):
            self._progress = max(0, min(100, round(100 * step[0] / step[1])))
        if base == "stopped":
            self._start_flash("stopped")
            self._stopped_armed = True
            self._was_substantive = False
        elif base == "ready":
            if self._stopped_armed:
                pass                    # the X is still showing; no Done
            elif self._was_substantive or self._status == "DONE":
                self._start_flash("done")
            self._was_substantive = False
        elif base == "done":
            self._start_flash("done")
            self._was_substantive = False
            base, label = "ready", "Ready"
        else:
            self._stop_flash()
            self._stopped_armed = False
            if base in _SUBSTANTIVE:
                self._was_substantive = True
        self._base, self._label = base, label

    def _start_flash(self, kind: str) -> None:
        self._flash = kind
        self._flash_timer.start()

    def _stop_flash(self) -> None:
        self._flash = ""
        self._flash_timer.stop()

    def _end_flash(self) -> None:
        self._flash = ""
        self._stopped_armed = False
        self._settle()
        self.changed.emit()

    def _on_user_said(self, e: dict) -> None:
        text = str(e.get("text", ""))
        self._messages.append({"who": "me", "body": text})
        self._transcript, self._reply = text, ""
        self._voice = True
        self._open_activity()

    def _on_reply(self, e: dict) -> None:
        text, reply_id = str(e.get("text", "")), str(e.get("reply_id", ""))
        final = e.get("final") is not False
        i = self._messages.find_reply(reply_id) if reply_id else -1
        if final and self._messages.recent("notice", text, DEDUPE_SECS) >= 0:
            # The notice already said this: one row, one card.
            if i >= 0:
                self._messages.remove(i)
            return
        if i < 0:
            self._messages.append({"who": "tenka", "body": text,
                                   "reply_id": reply_id})
        elif not final:
            # A piece: pieces are sentences, joined as the final will be.
            body = self._messages.rows()[i]["body"]
            text = f"{body} {text}" if body else text
            self._messages.update(i, body=text)
        else:
            self._messages.update(i, body=text)
        self._reply = text
        self._voice = True
        self._open_activity()

    def _on_notice(self, e: dict) -> None:
        kind = str(e.get("kind", "attention"))
        title, body = str(e.get("title", "")), str(e.get("body", ""))
        self._notice_seq += 1
        card_id = f"notice:{self._notice_seq}"
        self._cards[card_id] = {"card_id": card_id, "kind": kind, "title": title,
                                "body": body, "answers": [], "sent": False}
        i = self._messages.recent("tenka", body, DEDUPE_SECS) if body else -1
        if i >= 0:
            # The reply already said this: that row becomes the notice.
            self._messages.update(i, who="notice", title=title, kind=kind)
        else:
            self._messages.append({"who": "notice", "title": title,
                                   "body": body, "kind": kind})
        self._voice = False
        self._open_activity(card=True)

    def _on_confirm(self, e: dict) -> None:
        card_id = str(e.get("card_id", ""))
        answers = [a for a in (e.get("answers") or []) if isinstance(a, str) and a]
        if not card_id or not answers:
            return                      # a question with no buttons is not a card
        self._cards[card_id] = {
            "card_id": card_id, "kind": "confirm",
            "title": str(e.get("prompt", "")), "body": "",
            "answers": [{"label": a[:1].upper() + a[1:], "text": a} for a in answers],
            "sent": False}
        self._cards.move_to_end(card_id)
        self._voice = False
        self._open_activity(card=True)

    def _on_secret(self, e: dict) -> None:
        card_id = str(e.get("card_id", ""))
        if card_id:
            self._private[card_id] = {"type": "secret", "card_id": card_id,
                                      "kind": str(e.get("kind", "")),
                                      "title": str(e.get("title", "")),
                                      "body": str(e.get("body", "")),
                                      "forbidden_dirs": list(e.get("forbidden_dirs") or [])}

    def _on_ask_secret(self, e: dict) -> None:
        card_id = str(e.get("card_id", ""))
        if card_id:
            self._private[card_id] = {"type": "ask_secret", "card_id": card_id,
                                      "title": str(e.get("title", ""))}

    def _on_close_card(self, e: dict) -> None:
        card_id = str(e.get("card_id", ""))
        self._cards.pop(card_id, None)
        self._private.pop(card_id, None)

    def _on_lock(self, e: dict) -> None:
        self._locked = bool(e.get("locked"))
        if self._locked:
            self._mode = "pill"
            self._collapse_timer.stop()
            self._pending_sets.clear()
            self._set_timer.stop()
            self._release_focus()

    def _on_mic_state(self, e: dict) -> None:
        self._mic_on = bool(e.get("on"))

    def _on_settings(self, e: dict) -> None:
        rows = e.get("rows")
        self._settings = list(rows) if isinstance(rows, list) else []

    def _on_save_result(self, e: dict) -> None:
        self._last_save = {"key": str(e.get("key", "")),
                           "saved": bool(e.get("saved")),
                           "reason": str(e.get("reason", "")),
                           "needs_restart": bool(e.get("needs_restart"))}

    def _on_prefs(self, e: dict) -> None:
        self._position = e.get("position")
        self._autohide = bool(e.get("autohide"))

    # ─── What is on screen ───────────────────────────────────────────────────

    def _open_activity(self, card: bool = False) -> None:
        if self._locked or self._mode == "expanded":
            return
        self._mode = "activity"
        if card:
            self._collapse_timer.stop()

    def _settle(self) -> None:
        """Choose the collapse timer for what the activity card now shows."""
        if self._locked:
            self._mode = "pill"
            return
        if self._mode != "activity":
            self._collapse_timer.stop()
            return
        top = self._top_card()
        if top:
            if top["kind"] in _STICKY_CARDS:
                self._collapse_timer.stop()
            elif not self._collapse_timer.isActive():
                self._collapse_timer.start(NOTICE_HOLD_MS)
        elif self._voice:
            if self._phase() in ("ready", "done", "stopped"):
                if not self._collapse_timer.isActive():
                    self._collapse_timer.start(VOICE_HOLD_MS)
            else:
                self._collapse_timer.stop()
        else:
            self._mode = "pill"

    def _timed_collapse(self) -> None:
        if self._mode == "activity":
            self._forget_passing_cards()
            self._mode = "pill"
            self._voice = False
            self._settle()
            self.changed.emit()

    def _forget_passing_cards(self) -> None:
        """Reminders and "done" cards go once shown; they stay in the chat."""
        for card_id in [k for k, c in self._cards.items()
                        if c["kind"] in ("reminder", "done")]:
            del self._cards[card_id]

    def _release_focus(self) -> None:
        if self._focused:
            self._focused = False
            self.focusWanted.emit(False)

    # ─── From QML ────────────────────────────────────────────────────────────

    @Slot()
    def open(self) -> None:
        if self._locked:
            return
        self._mode, self._tab = "expanded", "chat"
        self._forget_passing_cards()
        self._voice = False
        self._settle()
        self.changed.emit()

    @Slot()
    def collapse(self) -> None:
        self._mode = "pill"
        self._voice = False
        self._forget_passing_cards()
        self._release_focus()
        self._settle()
        self.changed.emit()

    @Slot(str)
    def selectTab(self, name: str) -> None:  # noqa: N802 (QML name)
        if name in self.tabs:
            self._tab = name
            self.changed.emit()

    @Slot(bool)
    def wantFocus(self, on: bool) -> None:  # noqa: N802 (QML name)
        """A text field was clicked (True) or let go (False)."""
        on = bool(on) and not self._locked and self._mode == "expanded"
        if on != self._focused:
            self._focused = on
            self.focusWanted.emit(on)
            self.changed.emit()

    @Slot(str)
    def sendChat(self, text: str) -> None:  # noqa: N802 (QML name)
        text = text.strip()
        if text:
            self._emit({"type": "chat", "text": text})

    @Slot()
    def toggleMic(self) -> None:  # noqa: N802 (QML name)
        self._emit({"type": "mic", "on": not self._mic_on})

    @Slot()
    def stop(self) -> None:
        self._emit({"type": "stop"})

    @Slot(str, str)
    def answer(self, card_id: str, text: str) -> None:
        """A confirm button: sends the exact answer the card declared."""
        card = self._cards.get(card_id)
        if card is None or card["kind"] != "confirm" or card["sent"]:
            return
        if text not in [a["text"] for a in card["answers"]]:
            return
        if self._emit({"type": "chat", "text": text, "card_id": card_id}):
            card["sent"] = True         # until the card closes or is re-asked
            self.changed.emit()

    @Slot(str)
    def dismiss(self, card_id: str) -> None:
        """Put away a notice. Local: a notice asks nothing of the main side."""
        card = self._cards.get(card_id)
        if card is not None and card["kind"] != "confirm":
            del self._cards[card_id]
            self._settle()
            self.changed.emit()

    @Slot(str, "QVariant")
    def setValue(self, key: str, value: object) -> None:  # noqa: N802 (QML name)
        """A settings control changed. Coalesced: a dragged slider sends its
        latest value at most every `SET_DEBOUNCE_MS`."""
        if self._locked or not key:
            return
        self._pending_sets[key] = value
        if not self._set_timer.isActive():
            self._set_timer.start()

    def _flush_sets(self) -> None:
        pending, self._pending_sets = self._pending_sets, {}
        for key, value in pending.items():
            self._emit({"type": "set", "key": key, "value": value})

    @Slot(int, int)
    def dragged(self, x: int, y: int) -> None:
        """The person let go of a dragged notch at window position (x, y)."""
        if self._locked:
            return
        self.dragFinished.emit(int(x), int(y))
        self._emit({"type": "set_position", "value": {"x": int(x), "y": int(y)}})

    # ─── Outbound ────────────────────────────────────────────────────────────

    def _emit(self, event: dict) -> bool:
        """The one way out. While locked, only Stop (and closing the mic)."""
        if self._locked and not (
                event["type"] == "stop"
                or (event["type"] == "mic" and event.get("on") is False)):
            return False
        self.outbound.emit(event)
        return True
