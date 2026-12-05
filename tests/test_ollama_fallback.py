"""
tests/test_ollama_fallback.py — the local fallback asks for the configured model
and gets an answer from a thinking model.

The transport is faked: nothing here talks to a server.
"""

import asyncio

import pytest

from assistant import config
from assistant.llm import router
from assistant.llm.providers import ollama, provider_registry


class _Response:
    def raise_for_status(self):
        pass

    def json(self):
        return {"message": {"content": "ready"}}

    def iter_lines(self):
        return [b'{"message": {"content": "ready"}, "done": true}']


@pytest.fixture
def sent(monkeypatch):
    payloads = []

    def post(url, json=None, **_):
        payloads.append(json)
        return _Response()

    monkeypatch.setattr(ollama.requests, "post", post)
    # Only the local provider is reachable.
    for name in ("gemini", "groq", "cerebras"):
        monkeypatch.setattr(provider_registry.get(name), "chat", lambda *a, **k: None)
    for key in ("GEMINI_API_KEY", "GROQ_API_KEY", "CEREBRAS_API_KEY"):
        monkeypatch.setattr(config, key, "", raising=False)
    monkeypatch.setattr(config, "OLLAMA_MODEL", "my-own-model:2b")
    return payloads


def test_fallback_asks_for_the_configured_model(sent):
    result = asyncio.run(router.get_llm_response("hi", "sys", task_type="intent"))
    assert [p["model"] for p in sent] == ["my-own-model:2b"]
    assert (result.text, result.provider, result.model) == ("ready", "ollama", "my-own-model:2b")


def test_a_changed_model_applies_to_the_next_call(sent, monkeypatch):
    asyncio.run(router.get_llm_response("hi", "sys"))
    monkeypatch.setattr(config, "OLLAMA_MODEL", "another-model")
    asyncio.run(router.get_llm_response("hi", "sys"))
    assert [p["model"] for p in sent] == ["my-own-model:2b", "another-model"]


def test_chat_turns_thinking_off(sent):
    provider_registry.get("ollama").chat("hi", "sys")
    assert sent[-1]["think"] is False


def test_stream_turns_thinking_off(sent):
    async def drain():
        return [c async for c in provider_registry.get("ollama").stream("hi", "sys")]

    assert asyncio.run(drain()) == ["ready"]
    assert sent[-1]["think"] is False
