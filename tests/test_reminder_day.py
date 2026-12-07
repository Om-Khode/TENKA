"""A reminder keeps the day that was said (KI-52).

Live: "the zebrafish report submission is at 6 PM tomorrow", said at 01:23, was
saved for 6 PM that same day. The parser had no field for a day. The model now
names it as spoken and Python does the date arithmetic.

Run with:  py -3.11 -m pytest tests/test_reminder_day.py -v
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

# A Monday, early in the morning: every clock time below is still ahead today.
_NOW = datetime(2026, 12, 7, 1, 23)


async def _say(monkeypatch, day, value="18:00", now=_NOW,
               message="zebrafish report submission"):
    from assistant.llm import contracts

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    class _Today(date):
        @classmethod
        def today(cls):
            return now.date()

    prompts: list[str] = []

    async def _model(prompt, *a, **k):
        prompts.append(prompt)
        data = {"message": message, "type": "absolute", "value": value}
        if day is not None:
            data["day"] = day
        return json.dumps(data)

    saved: list[datetime] = []
    monkeypatch.setattr(contracts, "ask_for_intent", _model)
    monkeypatch.setattr(reminders, "datetime", _Clock)
    monkeypatch.setattr(reminders, "date", _Today)
    monkeypatch.setattr(reminders, "add_reminder",
                        lambda at, msg: saved.append(at))
    reply = await reminders.parse_and_save("irrelevant, the model is stubbed")
    return saved, reply, prompts[0]


@pytest.mark.parametrize("day,expected", [
    ("tomorrow", datetime(2026, 12, 8, 18, 0)),
    ("day_after_tomorrow", datetime(2026, 12, 9, 18, 0)),
    ("friday", datetime(2026, 12, 11, 18, 0)),
    ("Monday", datetime(2026, 12, 7, 18, 0)),
    ("12-25", datetime(2026, 12, 25, 18, 0)),
    ("01-05", datetime(2027, 1, 5, 18, 0)),
    ("2026-12-20", datetime(2026, 12, 20, 18, 0)),
    ("today", datetime(2026, 12, 7, 18, 0)),
    (None, datetime(2026, 12, 7, 18, 0)),
])
@pytest.mark.asyncio
async def test_the_named_day_is_the_saved_day(monkeypatch, day, expected):
    saved, reply, _ = await _say(monkeypatch, day)
    assert saved == [expected], reply


@pytest.mark.asyncio
async def test_the_model_is_asked_for_the_day(monkeypatch):
    _, _, prompt = await _say(monkeypatch, "tomorrow")
    assert '"day"' in prompt


@pytest.mark.asyncio
async def test_a_weekday_whose_time_has_passed_means_next_week(monkeypatch):
    saved, _, _ = await _say(monkeypatch, "monday", value="01:00")
    assert saved == [datetime(2026, 12, 14, 1, 0)]


@pytest.mark.asyncio
async def test_no_day_still_rolls_a_passed_time_to_tomorrow(monkeypatch):
    saved, _, _ = await _say(monkeypatch, None, value="01:00")
    assert saved == [datetime(2026, 12, 8, 1, 0)]


@pytest.mark.parametrize("day", ["today", "2026-12-01", "someday", "13-40"])
@pytest.mark.asyncio
async def test_a_day_that_cannot_be_honoured_saves_nothing(monkeypatch, day):
    saved, reply, _ = await _say(monkeypatch, day, value="01:00")
    assert saved == [], reply
    assert "remind you" not in reply.lower() or "when" in reply.lower()


@pytest.mark.parametrize("day,words", [
    ("today", "today at 6:00 PM"),
    ("tomorrow", "tomorrow at 6:00 PM"),
    ("friday", "Friday at 6:00 PM"),
    ("12-25", "Friday, December 25 at 6:00 PM"),
])
@pytest.mark.asyncio
async def test_the_confirmation_says_which_day(monkeypatch, day, words):
    _, reply, _ = await _say(monkeypatch, day)
    assert reply == (f"Got it! I'll remind you {words}: "
                     f"zebrafish report submission.")
