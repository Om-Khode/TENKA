"""A page the site refused to serve is a failed step, not a page to summarise.

Live: the reader fetched a bot-protection block page, TENKA summarised it as if
it were the content, and the planner recorded the step SUCCESS.

Run with:  py -3.11 -m pytest tests/test_browse_url_blocked.py -v
"""
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from assistant.actions import web  # noqa: E402
from assistant.actions.planner.planner import _step_failed  # noqa: E402

_BLOCKED = """Title: Attention Required!

URL Source: https://example.org/ticket

Warning: Target URL returned error 403: Forbidden

Markdown Content:
Sorry, you have been blocked.
"""

# The same words inside the page itself are content, not the reader's verdict.
_QUOTING = """Title: HTTP errors explained

URL Source: https://example.org/errors

Markdown Content:
Warning: Target URL returned error 403: Forbidden
is what a reader prints when a site refuses it.
"""


async def _browse(monkeypatch, page_text):
    import requests
    from assistant.llm import contracts

    asked: list[str] = []

    class _Response:
        text = page_text

        def raise_for_status(self):
            pass

    async def _model(prompt, *a, **k):
        asked.append(prompt)
        return "a summary"

    monkeypatch.setattr(requests, "get", lambda *a, **k: _Response())
    monkeypatch.setattr(contracts, "ask_for_synthesis", _model)
    reply = await web._browse_url_body({}, "", None, url="https://example.org/ticket")
    return reply, asked


@pytest.mark.asyncio
async def test_a_refused_page_is_not_summarised(monkeypatch):
    reply, asked = await _browse(monkeypatch, _BLOCKED)
    assert asked == []
    assert _step_failed(reply), reply


@pytest.mark.asyncio
async def test_a_page_that_quotes_the_warning_is_still_read(monkeypatch):
    reply, asked = await _browse(monkeypatch, _QUOTING)
    assert asked and not _step_failed(reply)


@pytest.mark.parametrize("wording", [
    "Nope, that page is locked. Not my fault this time.",
    "That page won't load for me. Could be behind a wall.",
])
@pytest.mark.asyncio
async def test_the_failure_is_seen_however_it_is_worded(monkeypatch, wording):
    monkeypatch.setattr(web, "personality_say", lambda key, **k: wording)
    reply, _ = await _browse(monkeypatch, _BLOCKED)
    assert reply == wording
    assert _step_failed(reply)
