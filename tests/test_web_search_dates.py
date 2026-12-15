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
    assert sent[0]["max_results"] == 8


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


from datetime import timedelta  # noqa: E402

# The handler uses the real clock, so these tests build their page titles from it.
NOW = date.today()
TODAY_MD = f"{NOW:%B} {NOW.day}"
RIGHT_DAY = NOW.strftime("%A")
WRONG_DAY = (NOW + timedelta(days=1)).strftime("%A")


# ─── Pages about another day ──────────────────────────────────────────────

from assistant.core.datetime_utils import names_another_day  # noqa: E402

TUESDAY = date(2026, 12, 15)


@pytest.mark.parametrize("title, url", [
    ("Wordle hint and answer for Sunday, December 15 | Site", "https://a.example/x"),
    ("Hints for Sunday 15th December", "https://a.example/x"),
    ("Answers for Monday, December 15 2025", "https://a.example/x"),
    ("Today's answer", "https://a.example/answers-2024-12-15"),
])
def test_a_page_that_shows_another_day_is_recognised(title, url):
    assert names_another_day(title, url, TUESDAY)


@pytest.mark.parametrize("title, url", [
    ("Answers for Tuesday, December 15", "https://a.example/x"),
    ("Strands answers December 15, 2026", "https://a.example/2026-12-15"),
    ("Today's puzzle answers", "https://a.example/x"),
    ("December 15, 2026 answer, with the 2025 one for comparison", "https://a.example/x"),
])
def test_a_page_with_no_contrary_cue_is_kept(title, url):
    assert not names_another_day(title, url, TUESDAY)


def _two_pages(posts):
    _, replies = posts
    replies.append({"results": [
        {"title": f"Answer for {WRONG_DAY}, {TODAY_MD}", "content": "STALE-ANSWER",
         "url": "https://a.example/old"},
        {"title": f"Answer for {RIGHT_DAY}, {TODAY_MD}, {NOW.year}", "content": "FRESH-ANSWER",
         "url": "https://a.example/new"},
    ]})


def test_dated_query_drops_pages_about_another_day(posts):
    _two_pages(posts)
    context = _search("today puzzle answers")
    assert "FRESH-ANSWER" in context
    assert "STALE-ANSWER" not in context


def test_dated_query_with_only_stale_pages_gives_the_model_nothing_to_mistake(posts):
    _, replies = posts
    replies.append({"results": [
        {"title": f"Answer for {WRONG_DAY}, {TODAY_MD}", "content": "STALE-ANSWER",
         "url": "https://a.example/old"}]})
    assert "STALE-ANSWER" not in _search("today puzzle answers")


def test_plain_query_does_not_filter_pages_by_date(posts):
    """History questions legitimately return old pages."""
    _two_pages(posts)
    context = _search("what happened on Sunday December 15")
    assert "STALE-ANSWER" in context and "FRESH-ANSWER" in context


def test_a_title_dated_to_another_day_is_recognised():
    assert names_another_day("Answers for December 14", "https://a.example/x", TUESDAY)
    assert names_another_day("Answers for Dec. 14, No. 1016", "https://a.example/x", TUESDAY)
    assert names_another_day("Hints for 14th of December", "https://a.example/x", TUESDAY)


def test_a_title_naming_the_day_among_others_is_kept():
    assert not names_another_day("Answers for Dec. 14 and Dec. 15", "https://a.example/x", TUESDAY)


def test_weekday_in_the_page_text_reveals_another_year():
    """The title carries no cue; the opening of the page says "Friday, December 15"."""
    body = "# Hint and answer #909 for Friday, December 15 ## Today's answer"
    assert names_another_day("Today's answer and hint for December 15", "https://a.example/x",
                             TUESDAY, body)


def test_right_weekday_in_the_page_text_is_kept():
    body = "# Hint and answer for Tuesday, December 15 ## Today's answer"
    assert not names_another_day("Today's answer and hint for December 15", "https://a.example/x",
                                 TUESDAY, body)


def test_a_weekday_beside_a_different_date_in_the_text_is_not_held_against_the_page():
    """"Monday, December 14" in a teaser for yesterday is not a claim about today."""
    body = "Yesterday, Monday, December 14, was a hard one. Today's is below."
    assert not names_another_day("Answers for December 15", "https://a.example/x", TUESDAY, body)


def test_handler_drops_a_page_whose_text_shows_another_year(posts):
    _, replies = posts
    replies.append({"results": [
        {"title": f"Today's answer and hint for {TODAY_MD}", "url": "https://a.example/old",
         "content": f"# Hint and answer #909 for {WRONG_DAY}, {TODAY_MD} STALE-ANSWER"},
        {"title": f"Today's answer for {TODAY_MD}", "url": "https://a.example/new",
         "content": f"# Answer for {RIGHT_DAY}, {TODAY_MD} FRESH-ANSWER"},
    ]})
    context = _search("today puzzle answers")
    assert "FRESH-ANSWER" in context and "STALE-ANSWER" not in context


def test_undated_pages_are_left_out_when_others_state_the_year(posts):
    """An undated page for "December 15" may be any year's. No negative cue
    separates it, so the pages that positively show this year win."""
    _, replies = posts
    replies.append({"results": [
        {"title": f"Answer for {TODAY_MD}", "url": "https://a.example/undated",
         "content": "UNDATED-ANSWER"},
        {"title": f"Answer for {TODAY_MD}, {NOW.year}", "url": "https://a.example/dated",
         "content": "DATED-ANSWER"},
    ]})
    context = _search("today puzzle answers")
    assert "DATED-ANSWER" in context and "UNDATED-ANSWER" not in context


def test_undated_pages_are_kept_when_none_states_the_year(posts):
    _, replies = posts
    replies.append({"results": [
        {"title": f"Answer for {TODAY_MD}", "url": "https://a.example/undated",
         "content": "UNDATED-ANSWER"}]})
    assert "UNDATED-ANSWER" in _search("today puzzle answers")


# ─── Nothing to read ──────────────────────────────────────────────────────

def test_empty_search_is_reported_not_answered_from_memory(posts, monkeypatch):
    """With no results the model has only the question and whatever else it was
    told, and answers from that. The handler must say nothing was found."""
    from assistant.llm import contracts
    called: list[str] = []

    async def fake(prompt, **_k):
        called.append(prompt)
        return "AN-INVENTED-ANSWER"

    monkeypatch.setattr(contracts, "ask_for_synthesis", fake)
    _, replies = posts
    replies.append({"results": []})
    out = asyncio.run(web._web_search_body(
        {"query": "today puzzle answers"}, "", None, False, query="today puzzle answers"))
    assert called == [], "synthesis ran with nothing to read"
    assert "couldn't find" in out


def test_a_dated_search_whose_pages_are_all_filtered_is_reported_the_same_way(posts, monkeypatch):
    from assistant.llm import contracts

    async def fake(prompt, **_k):
        raise AssertionError("synthesis ran with nothing to read")

    monkeypatch.setattr(contracts, "ask_for_synthesis", fake)
    _, replies = posts
    replies.append({"results": [
        {"title": f"Answer for {WRONG_DAY}, {TODAY_MD}", "content": "STALE", "url": "https://a.example/x"}]})
    out = asyncio.run(web._web_search_body(
        {"query": "today puzzle answers"}, "", None, False, query="today puzzle answers"))
    assert "couldn't find" in out
