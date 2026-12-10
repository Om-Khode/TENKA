"""browse_url takes the address out of an instruction instead of fetching the sentence.

Live: a planned step passed "fetch and summarize the content of https://..." as
the url, and the handler requested https://fetch and summarize the content of...

Run with:  py -3.11 -m pytest tests/test_browse_url_from_sentence.py -v
"""
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from assistant.actions import web  # noqa: E402

_LINK = "https://example.org/BMS/udHAj1D4M9"


async def _fetched(monkeypatch, value):
    seen: list[str] = []

    async def _body(params, llm_response, bridge, url):
        seen.append(url)
        return "ok"

    monkeypatch.setattr(web, "_browse_url_body", _body)
    await web.handle_browse_url({"url": value}, "", _from_planner=True)
    return seen


@pytest.mark.parametrize("value", [
    _LINK,
    f"fetch and summarize the content of {_LINK}",
    f"open {_LINK}.",
    f"read {_LINK} and then re-read {_LINK}",
])
@pytest.mark.asyncio
async def test_the_one_link_is_what_gets_fetched(monkeypatch, value):
    assert await _fetched(monkeypatch, value) == [_LINK]


@pytest.mark.asyncio
async def test_a_bare_domain_is_still_accepted(monkeypatch):
    assert await _fetched(monkeypatch, "example.org/page") == ["example.org/page"]


@pytest.mark.parametrize("value", [
    "fetch and summarize that page",
    "compare https://a.example.org and https://b.example.org",
])
@pytest.mark.asyncio
async def test_no_single_link_fetches_nothing(monkeypatch, value):
    assert await _fetched(monkeypatch, value) == []
