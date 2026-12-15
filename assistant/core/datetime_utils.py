"""Datetime context for LLM prompts.

Ensures LLMs can interpret relative date words ("today", "tomorrow")
in user input by providing the current date/time as absolute context.
"""

import re
from datetime import date, datetime, timedelta, timezone


def date_context_line() -> str:
    """One-line current date/time string for injection into LLM prompts."""
    now = datetime.now()
    return f"Current date/time: {now.strftime('%A, %B %d, %Y at %I:%M %p')}"


_RELATIVE_DAY_RE = re.compile(r"\b(today|tonight|tomorrow|yesterday)(?:'?s)?\b", re.IGNORECASE)
_DAY_OFFSET = {"today": 0, "tonight": 0, "tomorrow": 1, "yesterday": -1}


def relative_day(query: str, today: date | None = None) -> date | None:
    """The calendar date a query names with today, tonight, tomorrow or yesterday."""
    match = _RELATIVE_DAY_RE.search(query)
    if not match:
        return None
    return (today or date.today()) + timedelta(days=_DAY_OFFSET[match.group(1).lower()])


_YEAR_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_MONTH = (r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
          r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?")
_MONTH_NUMBER = {name: i for i, name in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
# "December 15" and "15th of December".
_DATE_RE = re.compile(
    rf"\b{_MONTH}\s+(\d{{1,2}})(?:st|nd|rd|th)?\b|\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTH}\b",
    re.IGNORECASE)
_WEEKDAY_RE = re.compile(rf"\b({'|'.join(_WEEKDAYS)})\b[,\s]+(?:the\s+)?", re.IGNORECASE)


def _dates_in(text: str) -> list[tuple[int, int, int]]:
    """(month, day, end offset) for each "December 15" / "15th December" in `text`."""
    found = []
    for m in _DATE_RE.finditer(text):
        name, day = (m.group(1), m.group(2)) if m.group(1) else (m.group(4), m.group(3))
        found.append((_MONTH_NUMBER[name[:3].lower()], int(day), m.start()))
    return found


def names_another_day(title: str, url: str, day: date, content: str = "") -> bool:
    """True when a page shows it is about a different day than `day`.

    A snippet often has no year, so last year's page for "Sunday, December 15"
    reads like today's to a model. Three cues, each checked in code:
    - a year in the title or address that is not `day`'s, with `day`'s absent;
    - a date in the title, none of which is `day`'s ("December 14");
    - `day`'s own date written with a weekday that is not `day`'s weekday, in the
      title or the start of the page ("Friday, December 15" on a Tuesday).
    """
    years = set(_YEAR_RE.findall(f"{title} {url}"))
    if years and str(day.year) not in years:
        return True

    titled = _dates_in(title)
    if titled and (day.month, day.day) not in {(m, d) for m, d, _ in titled}:
        return True

    head = f"{title}\n{content[:600]}"
    weekdays = []
    for month, number, start in _dates_in(head):
        if (month, number) != (day.month, day.day):
            continue
        before = _WEEKDAY_RE.findall(head[max(0, start - 20):start])
        if before:
            weekdays.append(before[-1].lower())
    return bool(weekdays) and day.strftime("%A").lower() not in weekdays


def shows_year(title: str, url: str, day: date) -> bool:
    """True when a page's title or address states `day`'s year."""
    return str(day.year) in _YEAR_RE.findall(f"{title} {url}")


def anchor_relative_day(query: str, today: date | None = None) -> str | None:
    """`query` with the absolute date of the day it names appended, or None.

    A search engine cannot resolve "today": it ranks pages by what they say, so
    "today's puzzle answers" returns last week's pages as readily as this one's.
    The date a page carries ("December 15") is what separates them. Do not add
    a recency window beside it: over five phrasings of one question the top
    result was right 5 times in 5 with the date alone, 3 in 5 with a week
    window and 1 in 5 with a day window, which favours pages that merely
    mention the date.
    """
    day = relative_day(query, today)
    if day is None:
        return None
    return f"{query} {day:%B} {day.day} {day.year}"


def humanize_relative(iso_timestamp: str) -> str:
    """"2 hours ago"-style rendering of a stored ISO timestamp, for speech.

    Same bucket semantics as session.py's _format_gap. Handles both
    tz-aware (backup's datetime.now(timezone.utc).isoformat()) and naive
    timestamps — a naive one is assumed to already be UTC.
    """
    try:
        then = datetime.fromisoformat(iso_timestamp)
    except (ValueError, TypeError):
        return "at an unknown time"

    now = datetime.now(timezone.utc)
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)

    total_seconds = int((now - then).total_seconds())
    if total_seconds < 300:
        return "just now"
    minutes = total_seconds // 60
    if minutes < 60:
        return f"{minutes} minutes ago"
    hours = total_seconds // 3600
    if hours < 24:
        return f"{hours} hours ago"
    days = total_seconds // 86400
    return f"{days} days ago"
