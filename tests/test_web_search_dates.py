"""Web search anchors a relative day to its date: "today" alone returns stale pages.

Run with:  py -3.11 -m pytest tests/test_web_search_dates.py -v
"""
import asyncio
from datetime import date

import pytest

from assistant.actions import web
from assistant.core.datetime_utils import anchor_relative_day


def test_today_gets_the_absolute_date():
    got = anchor_relative_day("today puzzle answers", today=date(2026, 12, 15))
    assert got == "today puzzle answers December 15 2026"


def test_tomorrow_and_yesterday_move_the_date():
    assert anchor_relative_day("games tomorrow", today=date(2026, 12, 31)).endswith(
        "January 1 2027")
    assert anchor_relative_day("scores yesterday", today=date(2026, 12, 15)).endswith(
        "December 14 2026")


@pytest.mark.parametrize("word", ["today's", "todays", "Today"])
def test_possessive_and_case_variants_match(word):
    assert anchor_relative_day(f"{word} answers", today=date(2026, 12, 15))


@pytest.mark.parametrize("query", ["who wrote hamlet", "holiday plans", "todayish"])
def test_no_relative_day_means_no_change(query):
    assert anchor_relative_day(query) is None


@pytest.fixture
def posts(monkeypatch):
    """Capture what is sent to the search API; each call pops the next reply."""
    sent: list[dict] = []
    replies: list[dict] = []

    class _Resp:
        def __init__(self, body):
            self._body = body

        def raise_for_status(self):
            pass

        def json(self):
            return self._body

    def fake_post(url, json=None, timeout=None):
        sent.append(json)
        body = replies.pop(0) if replies else {"results": [
            {"title": "t", "content": "c", "url": "https://example.org"}]}
        return _Resp(body)

    monkeypatch.setattr("requests.post", fake_post)
    monkeypatch.setattr(web, "_current_tavily_key", "test-key")
    monkeypatch.setattr(web.config, "TAVILY_API_KEYS", ["test-key"], raising=False)
    sent_replies = (sent, replies)
    return sent_replies


def _search(query: str) -> str:
    return asyncio.run(web._web_search_body(
        {"query": query}, "", None, True, query=query))


def test_relative_day_query_is_dated_and_has_no_recency_window(posts):
    """A recency window ranked worse than the date alone, so none is sent."""
    sent, _ = posts
    _search("today puzzle answers")
    (body,) = sent
    today = date.today()
    assert f"{today:%B} {today.day} {today.year}" in body["query"]
    assert "time_range" not in body


def test_relative_day_query_uses_the_deeper_search(posts):
    """Basic depth ranked last year's page for the same date first."""
    sent, _ = posts
    _search("today puzzle answers")
    assert sent[0]["search_depth"] == "advanced"


def test_plain_query_keeps_the_cheaper_search(posts):
    sent, _ = posts
    _search("who wrote hamlet")
    assert sent[0]["search_depth"] == "basic"


def test_plain_query_is_sent_untouched(posts):
    sent, _ = posts
    _search("who wrote hamlet")
    (body,) = sent
    assert body["query"] == "who wrote hamlet"
    assert "time_range" not in body
