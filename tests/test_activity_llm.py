"""The excerpt reaches exactly one provider and is retained nowhere. All SDKs faked."""
import json
import logging

import pytest

groq_sdk = pytest.importorskip("groq")
from google import genai  # noqa: E402

from assistant import config, telemetry  # noqa: E402
from assistant.llm import contracts  # noqa: E402
from assistant.llm.providers import base, groq as groq_mod, ollama, provider_registry  # noqa: E402

MARKER = "zebramarker"
EXCERPT = f"my essay about {MARKER} migration"
REPLY = json.dumps({"activity": "writing", "topic": MARKER, "confidence": 0.9})


class _NS:
    def __init__(self, **kw):
        self.__dict__.update(kw)


@pytest.fixture
def calls(monkeypatch):
    """Fake all three transports. `mode` selects what they do."""
    state = {"ollama": [], "gemini": [], "groq": [], "mode": "ok"}

    def act(name, payload):
        state[name].append(payload)
        if state["mode"] == "raise":
            raise RuntimeError(f"bad request echoing {payload}")
        if state["mode"] == "ratelimit":
            raise RuntimeError(f"429 rate limit echoing {payload}")
        return "" if state["mode"] == "empty" else REPLY

    class Response:
        def __init__(self, text):
            self.text = text
        def raise_for_status(self):
            if state["mode"] == "http":
                raise RuntimeError(f"500 for body {EXCERPT}")
        def json(self):
            return {"message": {"content": self.text}}

    monkeypatch.setattr(ollama.requests, "post",
                        lambda url, json=None, timeout=None: Response(act("ollama", json)))

    class Gemini:
        def __init__(self, **_):
            self.models = _NS(generate_content=lambda **kw: _NS(
                text=act("gemini", kw), usage_metadata=None))
        def close(self):
            pass

    monkeypatch.setattr(genai, "Client", Gemini)

    class Groq:
        def __init__(self, **_):
            self.chat = _NS(completions=_NS(create=lambda **kw: _NS(
                choices=[_NS(message=_NS(content=act("groq", kw)))], usage=None)))

    monkeypatch.setattr(groq_sdk, "Groq", Groq)
    monkeypatch.setattr(groq_mod, "GROQ_KEYS", ["k1", "k2"])
    monkeypatch.setattr(groq_mod, "_groq_key_cycle", iter(["k2", "k1"] * 5))
    monkeypatch.setattr(groq_mod, "_current_groq_key", "k1")
    monkeypatch.setattr(config, "GEMINI_API_KEY", "x", raising=False)
    monkeypatch.setattr(config, "ACTIVITY_LOCAL_MODEL", "local-model")
    monkeypatch.setattr(config, "ACTIVITY_CLOUD_PROVIDER", "gemini")
    monkeypatch.setattr(config, "ACTIVITY_CLOUD_MODEL", "cloud-model")

    async def never(*a, **k):
        raise AssertionError("router must not be used")
    monkeypatch.setattr(contracts, "get_llm_response", never)
    return state


def use_cloud(monkeypatch, provider):
    monkeypatch.setattr(config, "ACTIVITY_CLOUD_PROVIDER", provider)
    return "local" if provider == "ollama" else "cloud"


@pytest.mark.parametrize("provider", ["ollama", "gemini", "groq"])
@pytest.mark.parametrize("mode", ["ok", "raise", "ratelimit", "empty", "http"])
def test_no_log_record_holds_the_excerpt(calls, monkeypatch, caplog, provider, mode):
    route = "local" if provider == "ollama" else use_cloud(monkeypatch, provider)
    calls["mode"] = mode
    caplog.set_level(logging.DEBUG)
    contracts.ask_for_activity(EXCERPT, "someapp", route=route)
    assert calls[provider], "the fake was never reached"
    assert MARKER not in caplog.text


def test_local_goes_to_ollama_only_with_the_local_model(calls):
    assert contracts.ask_for_activity(EXCERPT, "someapp", route="local") == REPLY
    assert calls["ollama"][0]["model"] == "local-model"
    assert calls["ollama"][0]["think"] is False
    assert calls["gemini"] == calls["groq"] == []


def test_local_failure_never_falls_back_to_cloud(calls):
    calls["mode"] = "raise"
    assert contracts.ask_for_activity(EXCERPT, "someapp", route="local") is None
    assert calls["gemini"] == calls["groq"] == []


def test_cloud_uses_the_configured_provider_and_model(calls):
    assert contracts.ask_for_activity(EXCERPT, "someapp", route="cloud") == REPLY
    assert calls["gemini"][0]["model"] == "cloud-model"
    assert calls["ollama"] == calls["groq"] == []


def test_excerpt_is_sent_inside_the_untrusted_fence(calls):
    contracts.ask_for_activity(EXCERPT, "someapp", route="cloud")
    sent = calls["gemini"][0]["contents"]
    assert sent.index("BEGIN-") < sent.index(MARKER) < sent.rindex("END-")


@pytest.mark.parametrize("route", ["", "off", "auto"])
def test_unknown_route_makes_no_call(calls, route):
    assert contracts.ask_for_activity(EXCERPT, "someapp", route=route) is None
    assert calls["ollama"] == calls["gemini"] == calls["groq"] == []


def test_cloud_naming_the_local_provider_makes_no_call(calls, monkeypatch):
    monkeypatch.setattr(config, "ACTIVITY_CLOUD_PROVIDER", "ollama")
    assert contracts.ask_for_activity(EXCERPT, "someapp", route="cloud") is None
    assert calls["ollama"] == []


def test_provider_without_sensitive_support_is_not_called(calls, monkeypatch):
    seen = []
    leaky = _NS(name="leaky", chat=lambda *a, **k: seen.append(a))
    monkeypatch.setattr(config, "ACTIVITY_CLOUD_PROVIDER", "leaky")
    monkeypatch.setattr(provider_registry, "get", lambda name: leaky)
    assert contracts.ask_for_activity(EXCERPT, "someapp", route="cloud") is None
    assert seen == []


def test_telemetry_records_nothing(calls):
    seen = []
    token = telemetry.set_current_tracker(_NS(record_llm_result=seen.append))
    try:
        contracts.ask_for_activity(EXCERPT, "someapp", route="cloud")
    finally:
        telemetry.reset_current_tracker(token)
    assert seen == []


def test_ordinary_calls_log_as_before(calls, caplog):
    caplog.set_level(logging.DEBUG)
    provider_registry.get("ollama").chat("hi", "sys")
    assert MARKER in caplog.text
    assert "think" not in calls["ollama"][-1]
    assert not base.is_sensitive()


def test_sensitivity_does_not_outlive_the_call(calls):
    contracts.ask_for_activity(EXCERPT, "someapp", route="local")
    assert not base.is_sensitive()
