"""Gemini receives the words, whatever kind of string they arrive in.

Text typed in the notch is a `str` subclass. The Gemini library serialised it
as an empty part, so every call that passed it straight through was refused
with "Request has empty input".

No network: the library's request method is replaced and records the body.

Run with:  py -3.11 -m pytest tests/test_gemini_str_subclass.py -v
"""
import asyncio
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

pytest.importorskip("google.genai")
from google.genai._api_client import BaseApiClient  # noqa: E402

from assistant import config  # noqa: E402
from assistant.attachment import NotchText  # noqa: E402
from assistant.llm.providers.gemini import GeminiProvider  # noqa: E402


class _Sent(Exception):
    pass


@pytest.fixture
def sent(monkeypatch):
    """The `contents` of every request, none of which leaves the machine."""
    bodies = []

    def record(self, method, path, body, *args, **kwargs):
        bodies.append(body.get("contents"))
        raise _Sent

    monkeypatch.setattr(config, "GEMINI_API_KEY", "not-a-real-key")
    monkeypatch.setattr(BaseApiClient, "request", record)
    monkeypatch.setattr(BaseApiClient, "request_streamed", record)
    return bodies


def _words(contents):
    return [p.get("text") for c in contents for p in c.get("parts", [])]


def test_a_typed_message_reaches_the_model(sent):
    GeminiProvider().chat(NotchText("i have a dog"), "system")
    assert _words(sent[0]) == ["i have a dog"]


def test_typed_text_in_the_history_reaches_the_model(sent):
    GeminiProvider().chat(
        NotchText("what is it called"), "system",
        messages=[{"role": "user", "content": NotchText("i have a dog")}])
    assert _words(sent[0]) == ["i have a dog", "what is it called"]


def test_a_streamed_call_sends_the_words_too(sent):
    async def drain():
        async for _ in GeminiProvider().stream(NotchText("i have a dog"), "system"):
            pass

    try:
        asyncio.run(asyncio.wait_for(drain(), 10))
    except _Sent:
        pass
    assert sent, "no request was made"
    assert _words(sent[0]) == ["i have a dog"]
