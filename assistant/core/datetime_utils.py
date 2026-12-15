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
    match = _RELATIVE_DAY_RE.search(query)
    if not match:
        return None
    offset = _DAY_OFFSET[match.group(1).lower()]
    day = (today or date.today()) + timedelta(days=offset)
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
