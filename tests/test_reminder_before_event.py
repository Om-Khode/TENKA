"""A reminder set relative to an event ("2 hrs early") is saved before that event.

Live: after TENKA read a ticket for "Thu, 17 Dec 12:15 PM", "make a reminder for
that. remind me 2 hrs early at that day" came back as a -120 minute offset from
now and saved nothing. The parser never saw the reply that "that" referred to.

Run with:  py -3.11 -m pytest tests/test_reminder_before_event.py -v
"""
import json
import pathlib
import sys
from datetime import date, datetime

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from assistant import reminders  # noqa: E402

_NOW = datetime(2026, 12, 10, 19, 43)
_REPLY = "The ticket is for Thursday, December 17th, at 12:15 PM."


async def _say(monkeypatch, text, model_data, previous_reply=_REPLY):
    from assistant.llm import contracts

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return _NOW

    class _Today(date):
        @classmethod
        def today(cls):
            return _NOW.date()

    prompts: list[str] = []

    async def _model(prompt, *a, **k):
        prompts.append(prompt)
        return json.dumps(model_data)

    saved: list[datetime] = []
    monkeypatch.setattr(contracts, "ask_for_intent", _model)
    monkeypatch.setattr(reminders, "datetime", _Clock)
    monkeypatch.setattr(reminders, "date", _Today)
    monkeypatch.setattr(reminders, "add_reminder",
                        lambda at, msg: saved.append(at))
    reply = await reminders.parse_and_save(text, previous_reply=previous_reply)
    return saved, reply, prompts[0]


_EVENT = {"message": "Avengers movie", "event_time": "12:15", "day": "12-17"}


@pytest.mark.parametrize("text,expected", [
    ("remind me 2 hrs early at that day", datetime(2026, 12, 17, 10, 15)),
    ("remind me 30 minutes before that", datetime(2026, 12, 17, 11, 45)),
    ("remind me an hour before it", datetime(2026, 12, 17, 11, 15)),
    ("remind me half an hour earlier", datetime(2026, 12, 17, 11, 45)),
    ("remind me 1 day before", datetime(2026, 12, 16, 12, 15)),
])
@pytest.mark.asyncio
async def test_the_lead_time_is_subtracted_from_the_event(monkeypatch, text, expected):
    saved, reply, _ = await _say(monkeypatch, text, _EVENT)
    assert saved == [expected], reply


@pytest.mark.asyncio
async def test_the_model_sees_the_previous_reply_as_untrusted_data(monkeypatch):
    _, _, prompt = await _say(monkeypatch, "remind me 2 hours early", _EVENT)
    assert "December 17th" in prompt
    assert "untrusted" in prompt.lower()


@pytest.mark.asyncio
async def test_no_event_time_asks_instead_of_saving(monkeypatch):
    saved, reply, _ = await _say(
        monkeypatch, "remind me 2 hours early",
        {"message": "x", "event_time": None, "day": None}, previous_reply="")
    assert saved == []
    assert "what time" in reply.lower()


@pytest.mark.asyncio
async def test_a_plain_reminder_never_sees_the_previous_reply(monkeypatch):
    saved, _, prompt = await _say(
        monkeypatch, "remind me in 10 minutes to stretch",
        {"message": "stretch", "type": "offset", "value": 10})
    assert saved == [datetime(2026, 12, 10, 19, 53)]
    assert "December 17th" not in prompt
