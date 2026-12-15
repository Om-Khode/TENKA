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
    assert got.query == "today puzzle answers December 15 2026"
    assert got.offset == 0


def test_tomorrow_and_yesterday_move_the_date():
    tomorrow = anchor_relative_day("games tomorrow", today=date(2026, 12, 31))
    assert tomorrow.query.endswith("January 1 2027") and tomorrow.offset == 1
    yesterday = anchor_relative_day("scores yesterday", today=date(2026, 12, 15))
    assert yesterday.query.endswith("December 14 2026") and yesterday.offset == -1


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


def test_relative_day_query_is_dated_and_windowed(posts):
    sent, _ = posts
    _search("today puzzle answers")
    (body,) = sent
    today = date.today()
    assert f"{today:%B} {today.day} {today.year}" in body["query"]
    assert body["time_range"] == "day"


def test_tomorrow_is_dated_but_not_windowed(posts):
    """Tomorrow's pages do not exist yet, so a recency window would only hide
    the pages that name the date."""
    sent, _ = posts
    _search("what is on tomorrow")
    (body,) = sent
    assert "time_range" not in body
    assert str(date.today().year) in body["query"]


def test_plain_query_is_sent_untouched(posts):
    sent, _ = posts
    _search("who wrote hamlet")
    (body,) = sent
    assert body["query"] == "who wrote hamlet"
    assert "time_range" not in body


def test_empty_window_retries_without_it(posts):
    """An old page beats no page: the window must not turn an answer into none."""
    sent, replies = posts
    replies.append({"results": []})
    _search("today puzzle answers")
    assert len(sent) == 2
    assert sent[0]["time_range"] == "day"
    assert "time_range" not in sent[1]
