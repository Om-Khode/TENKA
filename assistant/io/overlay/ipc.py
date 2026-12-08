# assistant/io/overlay/ipc.py
"""overlay pipe protocol, version 3: JSON lines in both directions.

Engine -> overlay on the child's stdin; overlay -> engine on its stdout. Every
line is one object carrying `v` (must be `PROTOCOL_VERSION`) and `type`.
Versions 1 and 2 -- the one-way status pill -- are rejected: a child or a
parent from before the pipe was two-way cannot be half-understood.

To the overlay (`TO_OVERLAY`): `status`, `user_said`, `reply`, `lock`,
`secret`, `ask_secret`, `close_card`, `card_refused`, `confirm`, `notice`,
`settings`, `save_result`, `prefs`, `mic_state`, `open_settings_result`,
`cmd`, `attachment`. The names and fields of the
conversation, card and mic events are `io/ui_bus.py`'s; this table only
checks them.

From the overlay (`FROM_OVERLAY`): `chat`, `mic`, `stop`, `set`, `card_done`,
`secret_input`, `open_settings`, `want_settings`, `set_position`, `ready`,
`attach`, `grab`, `detach`.

**An error never quotes the line.** Lines carry replies and secrets, and an
error is something its reader logs. Every message below is built from this
module's own literals -- a field name, a type name from the tables -- never
from a value that arrived on the pipe.

Pure functions, no I/O.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

PROTOCOL_VERSION = 3

# The child's exit code for "the notch cannot start here" (Qt missing, the
# window would not load). The manager does not respawn a child that exits
# with it: the next one would fail the same way.
EXIT_UNAVAILABLE = 3

# Status phases a `status` event may carry (`io/status_broadcaster.py`'s
# `StatusPhase`). Another phase still parses, with a warning; the notch
# shows it as work.
KNOWN_PHASES: frozenset[str] = frozenset({
    "IDLE", "LISTENING", "THINKING", "PLANNING", "READING", "VISION",
    "CLICKING", "TYPING", "BROWSING", "HEALING", "SPEAKING", "DONE", "STOPPED",
})

# ─── Message tables ──────────────────────────────────────────────────────────
# type -> {field: expected type(s)}. A field listed here is required; a field
# in `_DEFAULTS` may be omitted. Extra fields pass through untouched.

_ANY = object()  # any JSON value except a missing one

TO_OVERLAY: dict[str, dict[str, object]] = {
    "status": {"phase": str},
    "user_said": {"text": str},
    "reply": {"text": str, "reply_id": str, "final": bool},
    "lock": {"locked": bool},
    "secret": {"card_id": str, "kind": str, "title": str, "body": str,
               "forbidden_dirs": list},
    "ask_secret": {"card_id": str, "title": str},
    "close_card": {"card_id": str, "reason": str},
    "card_refused": {"card_id": str},
    "confirm": {"card_id": str, "prompt": str, "answers": list},
    "notice": {"kind": str, "title": str, "body": str},
    "settings": {"rows": list},
    "save_result": {"key": str, "saved": bool},
    "prefs": {"position": _ANY, "autohide": bool},
    "mic_state": {"on": bool},
    "open_settings_result": {"opened": bool, "text": str},
    "cmd": {"cmd": str},
    "attachment": {"state": str, "name": str, "note": str},
}

FROM_OVERLAY: dict[str, dict[str, object]] = {
    "chat": {"text": str},
    "mic": {"on": bool},
    "stop": {},
    "set": {"key": str, "value": _ANY},
    "card_done": {"card_id": str},
    "secret_input": {"card_id": str, "text": str},
    "open_settings": {},
    "want_settings": {},
    "set_position": {"value": _ANY},
    "ready": {},
    "attach": {"path": str},
    "grab": {"left": int, "top": int, "width": int, "height": int},
    "detach": {},
}

_DEFAULTS: dict[str, dict[str, object]] = {
    "status": {"detail": "", "cursor_follows": False, "ts": 0.0,
               "step": None, "tier": None},
    "save_result": {"reason": "", "needs_restart": False},
}

# Status events may be dropped when the pipe is backed up: the next one
# supersedes them. So may a reply piece (`reply` with `final` false): the
# final event carries the whole text. Everything else carries state or words
# that must arrive. See `droppable()`.
DROPPABLE: frozenset[str] = frozenset({"status"})


def droppable(event: dict) -> bool:
    """May this event be dropped when the pipe is backed up?"""
    kind = event.get("type")
    return kind in DROPPABLE or (kind == "reply" and event.get("final") is False)

_TABLE: dict[str, dict[str, object]] = {**TO_OVERLAY, **FROM_OVERLAY}
assert not set(TO_OVERLAY) & set(FROM_OVERLAY), "a type in both directions"


@dataclass
class ParseResult:
    ok: bool
    event: dict | None = None
    error: str | None = None
    warning: str | None = None


def _type_ok(value: object, expected: object) -> bool:
    if expected is _ANY:
        return True
    if expected is bool:
        return isinstance(value, bool)
    # bool is an int subclass; a `True` where a string belongs is still wrong.
    return isinstance(value, expected) and not isinstance(value, bool)  # type: ignore[arg-type]


def parse_event(line: str) -> ParseResult:
    """One line of either direction. Never quotes the line in an error."""
    line = line.strip()
    if not line:
        return ParseResult(ok=False, error="empty line")
    try:
        payload = json.loads(line)
    except (json.JSONDecodeError, RecursionError):
        # Not `str(e)`: a decode error is harmless today, but the rule is that
        # nothing from the line reaches the message, not "nothing much".
        return ParseResult(ok=False, error="invalid json")

    if not isinstance(payload, dict):
        return ParseResult(ok=False, error="payload not an object")
    if "v" not in payload:
        return ParseResult(ok=False, error="missing 'v' field")
    # `type(...) is int`: 3.0 == 3 and True == 1, and neither is a version.
    if type(payload["v"]) is not int or payload["v"] != PROTOCOL_VERSION:
        return ParseResult(
            ok=False, error=f"version mismatch: supported {PROTOCOL_VERSION}")
    if "type" not in payload:
        return ParseResult(ok=False, error="missing 'type' field")
    kind = payload["type"]
    if not isinstance(kind, str) or kind not in _TABLE:
        return ParseResult(ok=False, error="unknown type")

    for name, value in _DEFAULTS.get(kind, {}).items():
        payload.setdefault(name, value)
    for name, expected in _TABLE[kind].items():
        if name not in payload:
            return ParseResult(ok=False, error=f"{kind} event missing '{name}'")
        if not _type_ok(payload[name], expected):
            return ParseResult(
                ok=False, error=f"{kind} event field '{name}' has the wrong type")

    warning = None
    if kind == "status" and payload["phase"] not in KNOWN_PHASES:
        warning = "unknown phase -- falling back to default"
    return ParseResult(ok=True, event=payload, warning=warning)


def encode(event: dict) -> str:
    """`event` as one protocol line, stamped with the current version.

    ASCII-only JSON, so the line survives a pipe whichever code page the other
    end decodes with.
    """
    return json.dumps({**event, "v": PROTOCOL_VERSION}) + "\n"
