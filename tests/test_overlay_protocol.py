# tests/test_overlay_protocol.py
"""Protocol v3 of the overlay pipe (`assistant/io/overlay/ipc.py`).

Run with:  py -3.11 -m pytest tests/test_overlay_protocol.py -v
Pure functions and an in-memory bus; nothing is spawned or drawn.
"""
import json

import pytest

from assistant.core.principal import LOCAL_PRINCIPAL, current_principal
from assistant.io.overlay.ipc import (
    DROPPABLE, FROM_OVERLAY, PROTOCOL_VERSION, TO_OVERLAY, droppable, encode,
    parse_event,
)
from assistant.io.ui_bus import UiBus

MARKER = "MARKER-7f3a-hunter2"


def _line(payload):
    return json.dumps(payload) + "\n"


# One well-formed example per type. A type added to the tables without an
# example here fails `test_every_type_has_an_example`.
EXAMPLES = {
    "status": {"type": "status", "phase": "CLICKING", "detail": "Send",
               "cursor_follows": True, "step": [2, 3], "tier": "vision",
               "ts": 1.0},
    "user_said": {"type": "user_said", "text": "hello"},
    "reply": {"type": "reply", "text": "hi", "reply_id": "r1", "final": True},
    "lock": {"type": "lock", "locked": True},
    "secret": {"type": "secret", "card_id": "c1", "kind": "recovery_phrase",
               "title": "Save this", "body": "words", "forbidden_dirs": ["/x"]},
    "ask_secret": {"type": "ask_secret", "card_id": "c2", "title": "Phrase"},
    "close_card": {"type": "close_card", "card_id": "c1", "reason": "closed"},
    "card_refused": {"type": "card_refused", "card_id": "c1"},
    "confirm": {"type": "confirm", "card_id": "pending:x", "prompt": "Sure?",
                "answers": ["yes", "no"]},
    "notice": {"type": "notice", "kind": "reminder", "title": "Reminder",
               "body": "stretch"},
    "settings": {"type": "settings", "rows": [{"key": "k"}]},
    "save_result": {"type": "save_result", "key": "k", "saved": False,
                    "reason": "out of range", "needs_restart": False},
    "prefs": {"type": "prefs", "position": "top_centre", "autohide": True},
    "mic_state": {"type": "mic_state", "on": True},
    "open_settings_result": {"type": "open_settings_result", "opened": False,
                             "text": "Studio is off."},
    "cmd": {"type": "cmd", "cmd": "quit"},
    "chat": {"type": "chat", "text": "what time is it"},
    "mic": {"type": "mic", "on": True},
    "stop": {"type": "stop"},
    "set": {"type": "set", "key": "k", "value": 1.5},
    "card_done": {"type": "card_done", "card_id": "c1"},
    "secret_input": {"type": "secret_input", "card_id": "c2", "text": "words"},
    "open_settings": {"type": "open_settings"},
    "want_settings": {"type": "want_settings"},
    "set_position": {"type": "set_position", "value": {"x": 10, "y": 0}},
    "ready": {"type": "ready"},
    "attach": {"type": "attach", "path": "C:/notes.txt"},
    "grab": {"type": "grab", "left": -10, "top": 0, "width": 40, "height": 20},
    "detach": {"type": "detach"},
    "attachment": {"type": "attachment", "state": "ready", "name": "notes.txt",
                   "note": "TXT"},
}


# ─── Versions ────────────────────────────────────────────────────────────────

def test_protocol_is_version_3():
    assert PROTOCOL_VERSION == 3


@pytest.mark.parametrize("v", [1, 2])
def test_older_versions_are_rejected(v):
    r = parse_event(_line({"v": v, "type": "status", "phase": "IDLE"}))
    assert r.ok is False
    assert "version" in r.error.lower()


@pytest.mark.parametrize("v", [999, "3", True, None, 3.5, 3.0])
def test_other_versions_are_rejected(v):
    r = parse_event(_line({"v": v, "type": "status", "phase": "IDLE"}))
    assert r.ok is False


def test_encode_stamps_the_version_and_one_line():
    line = encode({"type": "chat", "text": "a\nb", "v": 1})
    assert line.endswith("\n") and line.count("\n") == 1
    assert json.loads(line)["v"] == 3
    assert line.isascii(), "a non-ASCII line depends on the reader's code page"


# ─── Every type ──────────────────────────────────────────────────────────────

def test_the_brief_types_are_all_present():
    assert {"status", "user_said", "reply", "lock", "secret", "ask_secret",
            "close_card", "confirm", "settings", "save_result", "cmd",
            "notice", "prefs"} <= set(TO_OVERLAY)
    assert {"chat", "mic", "stop", "set", "card_done", "secret_input",
            "open_settings", "ready", "set_position"} <= set(FROM_OVERLAY)


def test_every_type_has_an_example():
    tables = set(TO_OVERLAY) | set(FROM_OVERLAY)
    assert tables, "walked nothing"
    assert set(EXAMPLES) == tables


@pytest.mark.parametrize("kind", sorted(EXAMPLES))
def test_each_type_round_trips(kind):
    sent = EXAMPLES[kind]
    r = parse_event(encode(sent))
    assert r.ok is True, r.error
    assert r.event == {**sent, "v": 3}


@pytest.mark.parametrize("kind", sorted(k for k in EXAMPLES if len(EXAMPLES[k]) > 1))
def test_each_required_field_is_required(kind):
    table = {**TO_OVERLAY, **FROM_OVERLAY}[kind]
    assert table, "walked nothing"
    for field in table:
        broken = {k: v for k, v in EXAMPLES[kind].items() if k != field}
        r = parse_event(encode(broken))
        assert r.ok is False, f"{kind} accepted without {field}"
        assert field in r.error


@pytest.mark.parametrize("kind,field,bad", [
    ("reply", "text", 5), ("reply", "final", "yes"), ("lock", "locked", 1),
    ("chat", "text", True), ("mic", "on", "on"), ("confirm", "answers", "yes"),
    ("secret", "forbidden_dirs", "/x"), ("card_done", "card_id", None),
])
def test_a_field_of_the_wrong_type_is_rejected(kind, field, bad):
    r = parse_event(encode({**EXAMPLES[kind], field: bad}))
    assert r.ok is False
    assert field in r.error


def test_status_defaults_fill_in():
    r = parse_event(encode({"type": "status", "phase": "IDLE"}))
    assert r.ok is True
    assert r.event["detail"] == "" and r.event["cursor_follows"] is False
    assert r.event["step"] is None and r.event["tier"] is None


def test_unknown_phase_accepted_with_warning():
    r = parse_event(encode({"type": "status", "phase": "NONSENSE"}))
    assert r.ok is True
    assert "phase" in r.warning.lower()


def test_only_status_and_reply_pieces_are_droppable():
    assert DROPPABLE == {"status"}
    assert droppable(EXAMPLES["status"])
    assert droppable({**EXAMPLES["reply"], "final": False})
    assert not droppable(EXAMPLES["reply"]), "a final reply carries the text"
    kept = [k for k in EXAMPLES if k != "status"]
    assert kept, "walked nothing"
    for kind in kept:
        assert not droppable(EXAMPLES[kind]), kind


# ─── ui_bus is the source of truth for names and fields ──────────────────────

def test_every_ui_bus_event_parses_as_a_to_overlay_type():
    bus = UiBus()
    got: list[dict] = []
    bus.subscribe(got.append)
    token = current_principal.set(LOCAL_PRINCIPAL)
    try:
        bus.user_said("hello")
        bus.reply("hi there", "r1", final=False)
        bus.reply("hi there", "r1")
        bus.secret("s1", "recovery_phrase", "Save", "a b c", ["/x"])
        bus.ask_secret("a1", "Phrase")
        bus.confirm("c1", "Sure?", ("yes", "no"))
        bus.close_card("c1", "closed")
        bus.notice("done", "Finished", "body")
        with bus.acting():
            bus.mic_state(True)
            replay = bus.replay()
            bus.mic_state(False)
    finally:
        current_principal.reset(token)
    kinds = {e["type"] for e in got}
    assert kinds == {"user_said", "reply", "secret", "ask_secret", "confirm",
                     "close_card", "notice", "lock", "mic_state"}, kinds
    got += replay
    for event in got + bus.replay():
        r = parse_event(encode(event))
        assert r.ok, (event["type"], r.error)
        assert event["type"] in TO_OVERLAY


# ─── Errors never quote the line ─────────────────────────────────────────────

@pytest.mark.parametrize("line", [
    MARKER,                                              # not json
    "{" + MARKER,                                        # truncated
    f'"{MARKER}"',                                       # not an object
    json.dumps({"type": "chat", "text": MARKER}),        # no v
    json.dumps({"v": MARKER, "type": "chat", "text": "x"}),
    json.dumps({"v": 2, "type": "chat", "text": MARKER}),
    json.dumps({"v": 3, "text": MARKER}),                # no type
    json.dumps({"v": 3, "type": MARKER}),                # unknown type
    json.dumps({"v": 3, "type": "reply", "text": MARKER}),        # missing
    json.dumps({"v": 3, "type": "reply", "text": 1, "reply_id": MARKER,
                "final": MARKER}),                       # wrong type
    json.dumps({"v": 3, "type": "status", "phase": MARKER}),      # warning
    json.dumps({"v": 3, "type": "secret_input", "card_id": MARKER}),
])
def test_an_error_or_warning_contains_none_of_the_line(line):
    r = parse_event(line + "\n")
    text = f"{r.error} {r.warning}"
    assert r.error or r.warning, "the case must produce a message"
    assert MARKER not in text
    assert "7f3a" not in text and "hunter2" not in text
