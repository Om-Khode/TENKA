"""The announcement asks, and anything else is a command.

Live: "You got a message from X." waited silently for a yes. The question was
spoken only after the user said something else, which swallowed that command.

Run with:  py -3.11 -m pytest tests/test_ask_to_read.py -v
"""
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import assistant.actions as act  # noqa: E402
from assistant.actions.pending_handlers import (  # noqa: E402
    handle_pending_incoming_message,
)


async def _answer(text):
    act.pending_incoming_messages.set(
        [{"sender_name": "Sam", "messages": [{"text": "running late"}]}],
        principal=act.LOCAL_PRINCIPAL)
    try:
        reply = await handle_pending_incoming_message(text)
        return reply, act.pending_incoming_messages.active
    finally:
        act.pending_incoming_messages.clear()


@pytest.mark.parametrize("text", [
    "yes", "ok", "okay", "yeah sure", "read it", "go ahead", "read it now",
    "what did they say",
])
@pytest.mark.asyncio
async def test_a_yes_reads_it(text):
    reply, _ = await _answer(text)
    assert reply == "Sam said: running late"


@pytest.mark.parametrize("text", [
    "no", "nope", "don't read it", "no need", "leave it", "not now",
])
@pytest.mark.asyncio
async def test_a_no_leaves_it(text):
    reply, still_asking = await _answer(text)
    assert reply is not None and "running late" not in reply
    assert not still_asking


@pytest.mark.parametrize("text", [
    "send hello to him", "what do you know", "open notepad", "hello",
    "take a screenshot now", "look at this",
])
@pytest.mark.asyncio
async def test_anything_else_runs_as_a_command_and_drops_the_question(text):
    reply, still_asking = await _answer(text)
    assert reply is None
    assert not still_asking


@pytest.mark.parametrize("count,tail", [
    (1, "Should I read it?"), (2, "Should I read them?"),
])
@pytest.mark.asyncio
async def test_the_announcement_asks(monkeypatch, count, tail):
    import asyncio

    from assistant import config, main

    said: list[str] = []

    async def _speak(text, *a, **k):
        said.append(text)

    note = {"type": "incoming_message", "chat_type": "private",
            "service": "chatapp", "sender": "100", "sender_name": "Sam",
            "text": "hey"}
    monkeypatch.setattr(main.messaging_bridge, "drain_notifications",
                        lambda: [dict(note) for _ in range(count)])
    monkeypatch.setattr(main.messaging_bridge, "note_announced", lambda *a: None)
    monkeypatch.setattr(main, "_notification_debounce_buffer", {})
    monkeypatch.setattr(config, "MESSAGING_NOTIFY_DEBOUNCE", 0.2, raising=False)
    monkeypatch.setattr(main.tts, "speak", _speak)
    monkeypatch.setattr(main.recording, "is_active", lambda: False)
    try:
        await main._drain_and_announce_notifications(None)
        monkeypatch.setattr(main.messaging_bridge, "drain_notifications",
                            lambda: [])
        await asyncio.sleep(0.3)
        await main._drain_and_announce_notifications(None)
    finally:
        act.pending_incoming_messages.clear()
    assert len(said) == 1 and said[0].endswith(tail), said
