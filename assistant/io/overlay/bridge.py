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
  the messages and cards QML reads. A body reaches QML only through
  `privateCard`, which only the private tab draws; the activity card and
  the chat get a bodiless "open to see it" card in its place. The private
  tab exists only while a private card is open.
- **Done means kept.** For the recovery key (`_KEEP_FIRST`), Done unlocks
  only after a save or a copy succeeded; a failed or cancelled save changes
  nothing. Other cards can always be closed. A Done that nothing answers
  can be pressed again after `DONE_RETRY_MS`, or at once when TENKA says it
  could not take it (`card_refused`). Saving refuses the card's
  `forbidden_dirs` (TENKA's own folders) by name and by file identity, and
  anything but a regular file. A copy is marked to stay out of clipboard
  history and cloud clipboard, and is cleared from the clipboard when the
  card is done or closes, if the clipboard still holds it.
- **A loaded file is bounded** (`secret_file.py`) and its phrase goes out
  as `secret_input`, never into a message or a card this side keeps.
- **No setting names.** Settings rows and notch preferences arrive as data
  (`settings`, `prefs`); nothing here knows which keys exist. The Settings
  tab is drawn from the rows alone (`settingGroups`): a new quick setting
  appears with no change here or in QML.
- **A control shows the real value.** A changed control shows the new value
  only until TENKA answers. A refused save puts back the value TENKA last
  reported and says it was not saved. No answer within `SAVE_WAIT_MS` (a
  set dropped as too many gets none) puts it back too, saying only that no
  answer has come; a late answer still counts. Each `set` carries a `seq`
  that its `save_result` echoes, so an answer to an older change never
  undoes a newer one. Opening the tab asks for fresh rows (`want_settings`).
- **Auto-hide leaves a way back.** An idle, empty notch with auto-hide on
  shrinks to a thin handle at the top of the screen; pointing at it shows
  the pill (`peek`) until the pointer has been away for `PEEK_HOLD_MS`.
- **A full-screen window in front hides it** (`hidden`), unless TENKA is
  acting -- Stop stays in reach -- or a question, a private card or a
  failure is waiting, the mic is open, or the person is using the notch.
  The host reports the full-screen window (`set_covered`) and hides the
  window.
- **One event, shown once.** A notice and a reply carrying the same text
  within `DEDUPE_SECS` become one chat row and one card.
- **Bounded.** The chat history keeps `MAX_MESSAGES` rows.
- **Nothing is logged.** No message body is ever printed.
"""
from __future__ import annotations

import os
import time
from collections import OrderedDict
from typing import Callable

from PySide6.QtCore import (QAbstractListModel, QByteArray, QMimeData,
                            QModelIndex, QObject, Qt, QTimer, QUrl, Property,
                            Signal, Slot)

from ...core.speech_text import speakable
from . import markdown, secret_file
from .secret_file import FileRefused

MAX_MESSAGES = 200
DEDUPE_SECS = 30.0
FLASH_MS = 1200            # Done / Stopped are shown this long
VOICE_HOLD_MS = 4000       # a spoken exchange stays on screen after it ends
READ_MS_PER_CHAR = 60      # a reply that was not spoken stays long enough to
READ_MAX_MS = 60_000       # read: this much per character, up to this
NOTICE_HOLD_MS = 8000      # a reminder or "done" card stays this long
SET_DEBOUNCE_MS = 150      # a dragged slider sends at most this often
DONE_RETRY_MS = 10000      # a Done nobody answered can be pressed again
SAVE_WAIT_MS = 4000        # a changed control waits this long for an answer
PEEK_HOLD_MS = 800         # an auto-hidden pill stays this long after the pointer leaves
RESTART_NOTE = "Applies after TENKA restarts."
WAITING_NOTE = ("A change saved elsewhere is waiting. It applies after TENKA "
                "restarts; this shows what is in use now.")
REFUSED_NOTE = "TENKA is busy and did not take that. Try again in a moment."
NO_ANSWER_NOTE = "No answer from TENKA yet. Showing the last value it reported."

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
_STICKY_CARDS = frozenset({"confirm", "attention", "private"})

# ─── Private cards ───────────────────────────────────────────────────────────
# Secret kinds -> the tab's label. Unknown kinds are drawn plainly.
_PRIVATE_LABELS = {"recovery_phrase": "Key", "studio_token": "Token",
                   "extension_token": "Token", "webintel_token": "Token",
                   "pairing": "Pairing"}
_KEEP_FIRST = frozenset({"recovery_phrase"})  # Done only after a save or copy
_SAVABLE = frozenset({"recovery_phrase"})
_COPYABLE = frozenset({"recovery_phrase", "studio_token", "extension_token",
                       "webintel_token"})
PRIVATE_HINT = "Shown only here in the notch. Open it to see it."

# Clipboard formats Windows reads to keep an entry out of clipboard history,
# cloud clipboard and clipboard monitors. Qt passes the bytes through as-is.
_WIN_MIME = 'application/x-qt-windows-mime;value="%s"'
_CLIPBOARD_PRIVATE = {
    "ExcludeClipboardContentFromMonitorProcessing": b"\0",
    "CanIncludeInClipboardHistory": b"\0\0\0\0",
    "CanUploadToCloudClipboard": b"\0\0\0\0",
}


def private_mime(text: str) -> QMimeData:
    """`text` as clipboard data marked private."""
    mime = QMimeData()
    mime.setText(text)
    for name, value in _CLIPBOARD_PRIVATE.items():
        mime.setData(_WIN_MIME % name, QByteArray(value))
    return mime


def clear_clipboard_if_holding(text: str) -> bool:
    """Empty the clipboard if it still holds exactly `text`; True if it did."""
    from PySide6.QtGui import QGuiApplication
    clipboard = QGuiApplication.clipboard()
    if clipboard is None or not text or clipboard.text() != text:
        return False
    clipboard.clear()
    return True


def write_private_clipboard(text: str) -> bool:
    from PySide6.QtGui import QGuiApplication
    clipboard = QGuiApplication.clipboard()
    if clipboard is None:
        return False
    clipboard.setMimeData(private_mime(text))
    return True


def _local_path(url: str) -> str:
    """A dialog's file URL, or a plain path, as a local path ("" if not one)."""
    if url.startswith("file:"):
        return QUrl(url).toLocalFile()
    return url


def _same_text(a: str, b: str) -> bool:
    return " ".join(a.split()).casefold() == " ".join(b.split()).casefold()


# ─── Settings rows ───────────────────────────────────────────────────────────

def choice_label(value: object) -> str:
    """A choice as a person reads it: "top_left" -> "Top left"."""
    text = str(value).replace("_", " ").strip()
    return text[:1].upper() + text[1:]


def restart_note(row: dict) -> str:
    """What a row says about restarting, the right way round: a toggle whose
    one live value is off says turning it on waits for a restart."""
    if not row.get("needs_restart"):
        return ""
    live = row.get("live_values") or []
    if row.get("control") == "toggle" and len(live) == 1 and isinstance(live[0], bool):
        return f"Turning it {'on' if live[0] is False else 'off'} applies after TENKA restarts."
    return "Some changes apply after TENKA restarts." if live else RESTART_NOTE


def settings_groups(rows: list) -> list:
    """`settings` rows as the Settings tab lays them out: groups in the
    order their first row arrives. Only what does not change with a value:
    a row's value and note are read per key (`NotchBridge.settingValue`,
    `settingNote`), so a new value does not rebuild a control mid-drag."""
    groups: "OrderedDict[str, list]" = OrderedDict()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("key"), str):
            continue
        choices = row.get("choices") if isinstance(row.get("choices"), list) else []
        groups.setdefault(str(row.get("group") or ""), []).append({
            "key": row["key"],
            "label": str(row.get("label") or row["key"]),
            "hint": str(row.get("hint") or ""),
            "control": str(row.get("control") or ""),
            "minimum": row.get("minimum"), "maximum": row.get("maximum"),
            "step": row.get("step"),
            "choices": [{"value": c, "label": choice_label(c)} for c in choices],
            "restart": bool(row.get("needs_restart")),
        })
    return [{"title": title, "rows": items} for title, items in groups.items()]


def _open_url(url: str) -> None:
    from PySide6.QtGui import QDesktopServices
    QDesktopServices.openUrl(QUrl(url))


def _set_clipboard(text: str) -> None:
    from PySide6.QtGui import QGuiApplication
    QGuiApplication.clipboard().setText(text)

ATTACH_ACK_MS = 5000       # TENKA says it is reading within this
ATTACH_READ_MS = 25000     # and finishes reading within this
CROP_SETTLE_MS = 150


def physical_rect(origin, ratio, drag, size) -> "tuple[int, int, int, int]":
    """A drag on one screen, in its own units, as screen pixels. Qt keeps a
    screen's origin in physical pixels and its size scaled."""
    x, y, w, h = drag
    left, right = sorted((x, x + w))
    top, bottom = sorted((y, y + h))
    left, top = max(0, left), max(0, top)
    right, bottom = min(size[0], right), min(size[1], bottom)
    return (origin[0] + round(left * ratio), origin[1] + round(top * ratio),
            max(0, round((right - left) * ratio)), max(0, round((bottom - top) * ratio)))



# ─── Chat history ────────────────────────────────────────────────────────────

class ChatModel(QAbstractListModel):
    """Rows: `who` is "me", "tenka" or "notice"; `title` only for notices."""

    _ROLES = ("who", "body", "title", "kind", "blocks")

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
            row = self._rows[index.row()]
            if self._ROLES[offset] == "blocks":
                # Only her words are formatted; yours are shown as typed.
                return (list(markdown.blocks(row["body"]))
                        if row["who"] == "tenka" else [])
            return row.get(self._ROLES[offset], "")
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
    # `held` alone: it changes from inside QML updates (a lock closing a
    # dialog), where a `changed` would re-evaluate every binding mid-update.
    heldChanged = Signal()
    selectorOpened = Signal(QObject)    # host keeps it out of captures
    # The settings tab's own: its layout (rebuilds the rows) and its values
    # (re-reads them). Not `changed`, which fires on every status line.
    layoutChanged = Signal()
    valuesChanged = Signal()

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
        # Replaced by tests: neither a browser nor the clipboard is touched there.
        self.open_url = _open_url
        self.set_clipboard = _set_clipboard
        self._voice = False             # the activity card shows a spoken exchange
        self._unspoken = False          # no speech since its reply appeared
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
        self._held: set[str] = set()    # dialogs/popups of ours now open
        self._attach: dict = {}         # the chip, as the engine reported it
        self._attached = ""             # name of the last one that was ready
        self._cropping = False
        self._attach_timer = QTimer(self)
        self._attach_timer.setSingleShot(True)
        self._attach_timer.timeout.connect(self._attach_silent)
        self._reopen: "dict | None" = None  # private card collapsed while shown
        self._pending_sets: dict[str, object] = {}
        # A changed control's value, shown until TENKA answers for its key.
        self._shown_values: dict[str, object] = {}
        self._await_rows: set[str] = set()      # saved; the rows will follow
        self._value_seq: dict[str, int] = {}    # a newer change or answer wins
        self._set_seq = 0                       # numbers every `set` sent
        self._sent_seq: dict[str, int] = {}     # key -> its newest sent `seq`
        self._notes: dict[str, tuple[str, str]] = {}   # key -> (text, kind)
        self._groups: list = []
        self._revision = 0
        self._studio_note = ""
        self._peek = False
        self._covered = False           # a full-screen window is in front
        # Seam: writes `text` to the clipboard marked private; True if done.
        self.write_clipboard: "Callable[[str], bool]" = write_private_clipboard
        # Seam: empties the clipboard if it still holds `text`.
        self.clear_clipboard: "Callable[[str], bool]" = clear_clipboard_if_holding

        self._flash_timer = self._single(FLASH_MS, self._end_flash)
        self._collapse_timer = self._single(VOICE_HOLD_MS, self._timed_collapse)
        self._set_timer = self._single(SET_DEBOUNCE_MS, self._flush_sets)
        self._peek_timer = self._single(PEEK_HOLD_MS, self._end_peek)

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
        for kinds in (("confirm",), ("private",), ("attention",),
                      ("reminder", "done")):
            for card in reversed(cards):
                if card["kind"] in kinds:
                    return dict(card)
        return {}

    def _confirm_card(self) -> dict:
        for card in reversed(list(self._cards.values())):
            if card["kind"] == "confirm":
                return dict(card)
        return {}

    def _top_private(self) -> "dict | None":
        """The private card on show: the newest one."""
        if not self._private:
            return None
        return self._private[next(reversed(self._private))]

    def _private_view(self) -> dict:
        card = self._top_private()
        if card is None:
            return {}
        kind = card["kind"]
        body = card.get("body", "")
        secret = card["type"] == "secret"
        keep_first = secret and kind in _KEEP_FIRST
        return {
            "card_id": card["card_id"], "type": card["type"], "kind": kind,
            "title": card["title"], "note": card.get("note", ""),
            "body": body,
            "words": body.split() if kind == "recovery_phrase" else [],
            "qr": list(card.get("qr_rows", [])),
            "canSave": secret and kind in _SAVABLE,
            "canCopy": secret and kind in _COPYABLE and bool(body),
            "saved": card["saved"], "copied": card["copied"],
            "canDone": secret and not card["sent"] and (
                not keep_first or card["saved"] or card["copied"]),
            "doneLabel": self._done_label(card),
            "sent": card["sent"], "message": card["message"],
        }

    @staticmethod
    def _done_label(card: dict) -> str:
        keep_first = card["type"] == "secret" and card["kind"] in _KEEP_FIRST
        return "Done" if keep_first or card.get("done_text") else "Close"

    def _tabs(self) -> list:
        return ["chat", "settings", "private"] if self._private else ["chat", "settings"]

    def _private_label(self) -> str:
        card = self._top_private()
        if card is None:
            return ""
        if card["type"] == "ask_secret":
            return "Key"
        return _PRIVATE_LABELS.get(card["kind"], "Private")

    def _hidden(self) -> bool:
        """Out of the way of a full-screen window in front -- but never
        while TENKA acts (Stop must stay in reach), while a question, a
        private card or a failure waits, while the mic is open (so it can be
        seen and closed), or while the person is using it."""
        if (not self._covered or self._locked or self._mic_on or self._focused
                or self._held):
            return False
        if self._mode == "expanded":
            return False
        return not any(c["kind"] in _STICKY_CARDS for c in self._cards.values())

    def set_covered(self, on: bool) -> None:
        """The host's report: a full-screen window is (not) in front."""
        if bool(on) != self._covered:
            self._covered = bool(on)
            self.changed.emit()

    def _shown(self) -> bool:
        """Auto-hide: nothing to show while idle, unless pointed at."""
        if not self._autohide or self._locked or self._mode != "pill" or self._peek:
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
    tabs = Property("QVariantList", _tabs, notify=changed)
    privateLabel = Property(str, _private_label, notify=changed)
    privateCard = Property("QVariantMap", _private_view, notify=changed)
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
    settingGroups = Property("QVariantList", lambda self: list(self._groups),
                             notify=layoutChanged)
    # Read by every value and note binding, so `valuesChanged` re-reads them.
    valueRevision = Property(int, lambda self: self._revision, notify=valuesChanged)
    studioNote = Property(str, lambda self: self._studio_note, notify=changed)
    position = Property("QVariant", lambda self: self._position, notify=changed)
    autohide = Property(bool, lambda self: self._autohide, notify=changed)
    shown = Property(bool, _shown, notify=changed)
    hidden = Property(bool, _hidden, notify=changed)
    focused = Property(bool, lambda self: self._focused, notify=changed)
    held = Property(bool, lambda self: bool(self._held), notify=heldChanged)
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
        if self._status == "SPEAKING":
            self._unspoken = False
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
            self._unspoken = True           # until SPEAKING says otherwise
            self._messages.append({"who": "tenka", "body": text,
                                   "reply_id": reply_id})
        else:
            # Always the whole reply so far: joining would lose its layout.
            self._messages.update(i, body=text)
        self._reply = speakable(text) or text
        self._voice = True
        if self._unspoken:
            self._collapse_timer.stop()     # its hold is chosen afresh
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
            # The private card this question is about, if it has one.
            "private": e.get("private") if isinstance(e.get("private"), str) else "",
            "sent": False}
        self._cards.move_to_end(card_id)
        self._voice = False
        self._open_activity(card=True)

    def _on_secret(self, e: dict) -> None:
        card_id = str(e.get("card_id", ""))
        if not card_id:
            return
        old = self._private.get(card_id)
        qr = e.get("qr")
        qr = qr if isinstance(qr, str) else ""
        if old is not None and old.get("qr") == qr:
            qr_rows = old["qr_rows"]
        else:
            try:
                qr_rows = secret_file.qr_rows(qr)
            except Exception:
                qr_rows = []        # no QR; the text still shows
        dirs = e.get("forbidden_dirs") or []
        self._open_private({
            "type": "secret", "card_id": card_id,
            "kind": str(e.get("kind", "")),
            "title": str(e.get("title", "")),
            "note": str(e.get("note", "") or ""),
            "body": str(e.get("body", "")),
            "done_text": str(e.get("done_text", "") or ""),
            "qr": qr, "qr_rows": qr_rows,
            "forbidden_dirs": [d for d in dirs if isinstance(d, str)]},
            keep=old)

    def _on_ask_secret(self, e: dict) -> None:
        card_id = str(e.get("card_id", ""))
        if card_id:
            self._open_private({
                "type": "ask_secret", "card_id": card_id, "kind": "",
                "title": str(e.get("title", "")),
                "note": str(e.get("note", "") or "")},
                keep=self._private.get(card_id))

    def _open_private(self, card: dict, keep: "dict | None") -> None:
        """Hold a private card (an update keeps what was already done with
        it) and put a bodiless "open to see it" card in the activity view."""
        if keep is not None and keep.get("body") == card.get("body"):
            card.update(saved=keep["saved"], copied=keep["copied"],
                        sent=keep["sent"], message=keep["message"])
        else:
            # New, or a new secret under the same card: nothing done yet.
            card.update(saved=False, copied=False, sent=False, message="")
        self._private.pop(card["card_id"], None)
        self._private[card["card_id"]] = card
        self._cards[card["card_id"]] = {
            "card_id": card["card_id"], "kind": "private",
            "title": card["title"], "body": PRIVATE_HINT, "answers": [],
            "sent": False}
        self._cards.move_to_end(card["card_id"])
        self._voice = False
        self._open_activity(card=True)

    def _on_close_card(self, e: dict) -> None:
        card_id = str(e.get("card_id", ""))
        self._cards.pop(card_id, None)
        self._forget_copy(self._private.pop(card_id, None))
        if self._reopen is not None and self._reopen["card_id"] == card_id:
            self._reopen = None
        if not self._private and self._tab == "private":
            self._tab = "chat"

    def _on_card_refused(self, e: dict) -> None:
        """TENKA could not take this card's answer: it may be sent again."""
        card = self._private.get(str(e.get("card_id", "")))
        if card is not None:
            card["sent"] = False
            card["message"] = REFUSED_NOTE

    def _on_lock(self, e: dict) -> None:
        self._locked = bool(e.get("locked"))
        if self._locked:
            self._mode = "pill"
            self._cropping = False
            self._collapse_timer.stop()
            # Changes not yet sent never will be: their controls go back.
            for key in self._pending_sets:
                self._revert(key, "Not saved: TENKA started acting on the desktop.")
            if self._pending_sets:
                self._values_moved()
            self._pending_sets.clear()
            self._set_timer.stop()
            self._release_focus()

    def _on_attachment(self, e: dict) -> None:
        state = str(e.get("state", ""))
        self._attach_timer.stop()
        if state == "none":
            self._attach, self._attached = {}, ""
            return
        name = str(e.get("name", "")) or self._attach.get("name", "")
        self._attach = {"state": state, "name": name, "note": str(e.get("note", ""))}
        if state == "preparing":
            self._attach_timer.start(ATTACH_READ_MS)
        elif state == "ready":
            if self._attached and name != self._attached:
                self.messages.append({"who": "notice", "title": "Attachment replaced",
                                      "body": name})
            self._attached = name

    def _attach_silent(self) -> None:
        """No word from TENKA: never leave it looking accepted."""
        self._attach = {"state": "failed", "name": self._attach.get("name", ""),
                        "note": "TENKA did not take it. Try again."}
        self.changed.emit()

    def _asked(self, name: str) -> None:
        self._attach = {"state": "preparing", "name": name, "note": ""}
        self._attach_timer.start(ATTACH_ACK_MS)
        self.changed.emit()

    @Property("QVariant", notify=changed)
    def attachment(self) -> dict:
        return self._attach

    @Property(bool, notify=changed)
    def cropping(self) -> bool:
        return self._cropping

    @Slot(str)
    def attachFile(self, address: str) -> None:  # noqa: N802 (QML name)
        if self._locked:
            return
        url = QUrl(address)
        if not url.isLocalFile():
            self._attach = {"state": "failed", "name": "",
                            "note": "I can only attach files on this computer."}
            self.changed.emit()
            return
        path = url.toLocalFile()
        if self._emit({"type": "attach", "path": path}):
            self._asked(path.rstrip("/").rsplit("/", 1)[-1])

    @Slot()
    def removeAttachment(self) -> None:  # noqa: N802 (QML name)
        self._attach_timer.stop()
        if self._emit({"type": "detach"}):
            self._attach, self._attached = {}, ""
            self.changed.emit()

    @Slot()
    def startCrop(self) -> None:  # noqa: N802 (QML name)
        if self._locked or self._cropping:
            return
        self.collapse()
        self._cropping = True
        self.changed.emit()

    @Slot()
    def cancelCrop(self) -> None:  # noqa: N802 (QML name)
        if self._cropping:
            self._cropping = False
            self.open()
            self.changed.emit()

    @Slot(int, int, float, int, int, int, int, int, int)
    def cropped(self, ox, oy, ratio, screen_w, screen_h, x, y, w, h) -> None:
        if not self._cropping:
            return
        left, top, width, height = physical_rect(
            (ox, oy), ratio, (x, y, w, h), (screen_w, screen_h))
        if width < 5 or height < 5:
            self.cancelCrop()
            return
        self._cropping = False
        self.changed.emit()

        def _send() -> None:
            if self._emit({"type": "grab", "left": left, "top": top,
                           "width": width, "height": height}):
                self._asked("Screen area")
            self.open()

        # After the dimming windows have really gone from the screen.
        QTimer.singleShot(CROP_SETTLE_MS, self, _send)

    @Slot(QObject)
    def selectorShown(self, window) -> None:  # noqa: N802 (QML name)
        self.selectorOpened.emit(window)

    def _on_mic_state(self, e: dict) -> None:
        self._mic_on = bool(e.get("on"))

    def _on_settings(self, e: dict) -> None:
        rows = e.get("rows")
        self._settings = list(rows) if isinstance(rows, list) else []
        groups = settings_groups(self._settings)
        if groups != self._groups:
            self._groups = groups
            self.layoutChanged.emit()
        # A saved change is now in the rows: they are the truth again.
        for key in self._await_rows:
            self._shown_values.pop(key, None)
        self._await_rows.clear()
        self._values_moved()

    def _on_save_result(self, e: dict) -> None:
        self._last_save = {"key": str(e.get("key", "")),
                           "saved": bool(e.get("saved")),
                           "reason": str(e.get("reason", "")),
                           "needs_restart": bool(e.get("needs_restart"))}
        key = self._last_save["key"]
        seq = e.get("seq")
        if key in self._pending_sets or (
                type(seq) is int and seq != self._sent_seq.get(key, seq)):
            return                  # answers an older change; a newer one is coming
        self._value_seq[key] = self._value_seq.get(key, 0) + 1   # no timeout now
        if self._last_save["saved"]:
            if key in self._shown_values:
                self._await_rows.add(key)
            if self._last_save["needs_restart"]:
                self._notes[key] = ("Saved. " + RESTART_NOTE, "restart")
            else:
                self._notes.pop(key, None)
        else:
            reason = self._last_save["reason"].rstrip(".") or "refused"
            self._revert(key, f"Not saved: {reason}.")
        self._values_moved()

    def _revert(self, key: str, note: str, kind: str = "error") -> None:
        """Show the value TENKA last reported for `key`, and say why."""
        self._shown_values.pop(key, None)
        self._await_rows.discard(key)
        self._notes[key] = (note, kind)

    def _values_moved(self) -> None:
        self._revision += 1
        self.valuesChanged.emit()

    def _row(self, key: str) -> dict:
        for row in self._settings:
            if isinstance(row, dict) and row.get("key") == key:
                return row
        return {}

    @Slot(str, result="QVariant")
    def settingValue(self, key: str) -> object:  # noqa: N802 (QML name)
        """What `key`'s control shows: a change awaiting its answer, else
        the value TENKA last reported."""
        if key in self._shown_values:
            return self._shown_values[key]
        return self._row(key).get("value")

    @Slot(str, result="QVariantMap")
    def settingNote(self, key: str) -> dict:  # noqa: N802 (QML name)
        """The line under `key`'s row: {text, kind}; kind is "error" for a
        change that was not saved, "waiting" for one with no answer yet,
        "restart" for one that waits for a restart -- including a value
        stored elsewhere that the row's `waiting` says is not applied."""
        row = self._row(key)
        if key in self._notes:
            text, kind = self._notes[key]
        elif row.get("waiting") is True:
            text, kind = WAITING_NOTE, "restart"
        else:
            text = restart_note(row)
            kind = "restart" if text else ""
        return {"text": text, "kind": kind}

    def _on_open_settings_result(self, e: dict) -> None:
        self._studio_note = str(e.get("text", ""))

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
                    hold = VOICE_HOLD_MS
                    if self._unspoken:
                        hold = max(hold, min(READ_MAX_MS,
                                             len(self._reply) * READ_MS_PER_CHAR))
                    self._collapse_timer.start(hold)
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
        """Expand on Chat -- or on the private tab, if it was showing when
        the notch was collapsed and the same card is still the one on show,
        and no question is waiting (that is answered in Chat)."""
        if self._locked:
            return
        card, self._reopen = self._reopen, None
        self._mode, self._tab = "expanded", "chat"
        top = self._top_private()
        if (card is not None and top is not None and not self._confirm_card()
                and top["card_id"] == card["card_id"]
                and top.get("body") == card.get("body")):
            self._tab = "private"
        self._forget_passing_cards()
        self._voice = False
        self._settle()
        self.changed.emit()

    @Slot()
    def collapse(self) -> None:
        self._reopen = (self._top_private()
                        if self._mode == "expanded" and self._tab == "private"
                        else None)
        self._mode = "pill"
        self._voice = False
        self._studio_note = ""
        self._forget_passing_cards()
        self._release_focus()
        self._settle()
        self.changed.emit()

    @Slot(str)
    def selectTab(self, name: str) -> None:  # noqa: N802 (QML name)
        if name in self.tabs:
            self._tab = name
            self.changed.emit()
            if name == "settings":
                # Changed by /set, Studio or voice since: ask for the truth.
                self._emit({"type": "want_settings"})

    @Slot(str, bool)
    def holdOpen(self, name: str, on: bool) -> None:  # noqa: N802 (QML name)
        """A dialog or popup of the notch's own opened (True) or closed.
        While any is open, a press outside the shape is the person using it,
        so the host does not collapse the notch."""
        before = bool(self._held)
        (self._held.add if on else self._held.discard)(str(name))
        if bool(self._held) != before:
            self.heldChanged.emit()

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
        if card is not None and card["kind"] not in ("confirm", "private"):
            del self._cards[card_id]
            self._settle()
            self.changed.emit()

    @Slot(str)
    def openLink(self, url: str) -> None:  # noqa: N802 (QML name)
        """A link in a reply was clicked."""
        if self._locked or not markdown.web_link(url):
            return
        self.open_url(url)

    @Slot(str)
    def copyText(self, text: str) -> None:  # noqa: N802 (QML name)
        """A code box's Copy."""
        if not self._locked and text:
            self.set_clipboard(text)

    @Slot(str, "QVariant")
    def setValue(self, key: str, value: object) -> None:  # noqa: N802 (QML name)
        """A settings control changed. Coalesced: a dragged slider sends its
        latest value at most every `SET_DEBOUNCE_MS`."""
        if self._locked or not key:
            return
        self._pending_sets[key] = value
        if not self._set_timer.isActive():
            self._set_timer.start()
        # Shown until TENKA answers, or put back if it does not.
        self._shown_values[key] = value
        self._await_rows.discard(key)
        self._notes.pop(key, None)
        seq = self._value_seq[key] = self._value_seq.get(key, 0) + 1
        # `self` as the context: no call after the bridge is gone.
        QTimer.singleShot(SAVE_WAIT_MS, self, lambda: self._no_answer(key, seq))
        self._values_moved()

    def _no_answer(self, key: str, seq: int) -> None:
        if self._value_seq.get(key) == seq and key in self._shown_values:
            self._revert(key, NO_ANSWER_NOTE, "waiting")
            self._values_moved()

    def _flush_sets(self) -> None:
        pending, self._pending_sets = self._pending_sets, {}
        for key, value in pending.items():
            self._set_seq += 1
            if self._emit({"type": "set", "key": key, "value": value,
                           "seq": self._set_seq}):
                self._sent_seq[key] = self._set_seq

    @Slot()
    def openSettings(self) -> None:  # noqa: N802 (QML name)
        """All settings: TENKA opens Studio, or says how to turn it on."""
        if self._emit({"type": "open_settings"}):
            self._studio_note = ""
            self.changed.emit()

    @Slot(bool)
    def peek(self, on: bool) -> None:
        """The pointer is on (True) or has left the notch. An auto-hidden
        pill shows while pointed at and for `PEEK_HOLD_MS` after."""
        if on:
            self._peek_timer.stop()
            if not self._peek:
                self._peek = True
                self.changed.emit()
        elif self._peek:
            self._peek_timer.start()

    def _end_peek(self) -> None:
        if self._peek:
            self._peek = False
            self.changed.emit()

    @Slot(int, int)
    def dragged(self, x: int, y: int) -> None:
        """The person let go of a dragged notch at window position (x, y)."""
        if self._locked:
            return
        self.dragFinished.emit(int(x), int(y))
        self._emit({"type": "set_position", "value": {"x": int(x), "y": int(y)}})

    # ─── Private cards (from QML) ────────────────────────────────────────────
    # Each takes the card's id and acts only on that card while it is open,
    # and does nothing at all while TENKA is acting.

    def _usable(self, card_id: str, kind: str = "secret") -> "dict | None":
        if self._locked:
            return None
        card = self._private.get(card_id)
        if card is None or card["type"] != kind:
            return None
        return card

    def _forget_copy(self, card: "dict | None") -> None:
        """A secret this card copied does not outlive it on the clipboard --
        unless the person has copied something else since."""
        if card is None or not card.get("copied"):
            return
        try:
            self.clear_clipboard(card.get("body", ""))
        except Exception:
            pass

    def _unstick(self, card_id: str, body: str) -> None:
        """Done went out and nothing closed the card: let it be pressed
        again rather than leave the card stuck."""
        card = self._private.get(card_id)
        if card is not None and card["sent"] and card.get("body") == body:
            card["sent"] = False
            card["message"] = "No answer yet. Press it again, or answer in the chat."
            self.changed.emit()

    def _say(self, card: dict, message: str) -> None:
        card["message"] = message
        self.changed.emit()

    @Slot()
    def openPrivate(self) -> None:  # noqa: N802 (QML name)
        if self._locked or not self._private:
            return
        self._mode, self._tab = "expanded", "private"
        self._voice = False
        self._settle()
        self.changed.emit()

    @Slot(str)
    def openPrivateCard(self, card_id: str) -> None:  # noqa: N802 (QML name)
        """A question's "See card": open private card `card_id` -- only if an
        open question names it as its own, and it is the one in front, which
        is the only one the private tab shows. Answers nothing."""
        top = self._top_private()
        if self._locked or top is None or not card_id or top["card_id"] != card_id:
            return
        if not any(c["kind"] == "confirm" and c.get("private") == card_id
                   for c in self._cards.values()):
            return
        self.openPrivate()

    @Slot(str, str)
    def saveTo(self, card_id: str, url: str) -> None:  # noqa: N802 (QML name)
        """The Save dialog picked `url`. Writes the recovery file unless the
        place is one of TENKA's own folders (links resolved)."""
        card = self._usable(card_id)
        if card is None or card["kind"] not in _SAVABLE:
            return
        path = _local_path(str(url or ""))
        if not path:
            self._say(card, "Couldn't save there. Pick a folder on this computer.")
            return
        try:
            refused = secret_file.inside_any(path, card["forbidden_dirs"])
        except (OSError, RuntimeError, ValueError):
            refused = True
        if refused:
            self._say(card, "That folder belongs to TENKA. Save it somewhere else.")
            return
        if os.path.lexists(path) and not secret_file.is_regular_file(path):
            self._say(card, "That isn't a file TENKA can write. Pick another name.")
            return
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(secret_file.recovery_file_text(card["body"]))
        except (OSError, ValueError):
            self._say(card, "Couldn't save the file there.")
            return
        card["saved"] = True
        self._say(card, "Saved.")

    @Slot(str)
    def copySecret(self, card_id: str) -> None:  # noqa: N802 (QML name)
        card = self._usable(card_id)
        if card is None or card["kind"] not in _COPYABLE or not card["body"]:
            return
        try:
            ok = bool(self.write_clipboard(card["body"]))
        except Exception:
            ok = False
        if ok:
            card["copied"] = True
            label = self._done_label(card)
            self._say(card, f"Copied. Paste it where it goes before you press "
                            f"{label} or this card closes: that empties the "
                            f"clipboard. It stays out of clipboard history.")
        else:
            self._say(card, "Couldn't copy it.")

    @Slot(str)
    def finish(self, card_id: str) -> None:
        """Done (or Close) on a secret card."""
        card = self._usable(card_id)
        if card is None or card["sent"]:
            return
        if card["kind"] in _KEEP_FIRST and not (card["saved"] or card["copied"]):
            return
        if self._emit({"type": "card_done", "card_id": card_id}):
            card["sent"] = True
            self._forget_copy(card)
            body = card.get("body", "")
            QTimer.singleShot(DONE_RETRY_MS, lambda: self._unstick(card_id, body))
            self.changed.emit()

    @Slot(str, str)
    def submitSecret(self, card_id: str, text: str) -> None:  # noqa: N802 (QML name)
        """The hidden input was submitted."""
        card = self._usable(card_id, "ask_secret")
        if card is None:
            return
        text = " ".join(str(text or "").split())
        if not text:
            return
        if self._emit({"type": "secret_input", "card_id": card_id, "text": text}):
            self._say(card, "Sent. TENKA's answer is in the chat.")

    @Slot(str, str)
    def loadFrom(self, card_id: str, url: str) -> None:  # noqa: N802 (QML name)
        """The Open dialog picked a recovery file."""
        card = self._usable(card_id, "ask_secret")
        if card is None:
            return
        path = _local_path(str(url or ""))
        try:
            if not path:
                raise FileRefused("Couldn't read that file.")
            phrase = secret_file.read_recovery_file(path)
        except FileRefused as e:
            self._say(card, str(e))
            return
        if self._emit({"type": "secret_input", "card_id": card_id, "text": phrase}):
            self._say(card, "Loaded. TENKA's answer is in the chat.")

    # ─── Outbound ────────────────────────────────────────────────────────────

    def _emit(self, event: dict) -> bool:
        """The one way out. While locked, only Stop (and closing the mic)."""
        if self._locked and not (
                event["type"] == "stop"
                or (event["type"] == "mic" and event.get("on") is False)):
            return False
        self.outbound.emit(event)
        return True
