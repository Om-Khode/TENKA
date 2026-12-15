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


# ─── What the answering model is given ────────────────────────────────────

LONG = "x" * 1500 + " THE-ANSWER"


def _long_result():
    return {"results": [{"title": "t", "content": LONG, "url": "https://example.org"}],
            "answer": "BLENDED"}


def test_dated_query_does_not_trust_the_search_engines_blended_answer(posts):
    """Its "answer" mixed a 2025 page's solution into a 2026 date."""
    sent, replies = posts
    replies.append(_long_result())
    context = _search("today puzzle answers")
    assert sent[0]["include_answer"] is False
    assert "BLENDED" not in context


def test_plain_query_still_uses_the_blended_answer(posts):
    sent, replies = posts
    replies.append(_long_result())
    context = _search("who wrote hamlet")
    assert sent[0]["include_answer"] is True
    assert "BLENDED" in context


def test_dated_query_reads_far_enough_into_a_page_to_reach_its_answer(posts):
    """The answer sat past the old 400-character cut, so it never reached the model."""
    _, replies = posts
    replies.append(_long_result())
    assert "THE-ANSWER" in _search("today puzzle answers")


def test_plain_query_keeps_the_short_cut(posts):
    _, replies = posts
    replies.append(_long_result())
    assert "THE-ANSWER" not in _search("who wrote hamlet")


def test_dated_query_looks_at_more_pages(posts):
    sent, _ = posts
    _search("today puzzle answers")
    assert sent[0]["max_results"] == 5


def _synthesis_prompt(query: str, monkeypatch, posts) -> str:
    from assistant.llm import contracts
    seen: list[str] = []

    async def fake(prompt, **_k):
        seen.append(prompt)
        return "ok"

    monkeypatch.setattr(contracts, "ask_for_synthesis", fake)
    asyncio.run(web._web_search_body({"query": query}, "", None, False, query=query))
    assert len(seen) == 1, "synthesis was not reached"
    return seen[0]


def test_dated_query_tells_the_model_to_ignore_other_dates(posts, monkeypatch):
    assert "ignore the rest" in _synthesis_prompt("today puzzle answers", monkeypatch, posts)


def test_plain_query_prompt_has_no_date_instruction(posts, monkeypatch):
    assert "ignore the rest" not in _synthesis_prompt("who wrote hamlet", monkeypatch, posts)
