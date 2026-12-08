"""Connecting a service: pasted values stay private, and success is never made up.

Nothing here reaches the network or the desktop: the credential store, the setup
page opener and the code runner are all replaced.
"""
import asyncio
import logging
import time
from pathlib import Path

import pytest

import assistant.actions as actions
from assistant import credentials, intent
from assistant.actions import pending_handlers
from assistant.core import claims, sensitive_input
from assistant.core.principal import LOCAL_PRINCIPAL
from assistant.core.speech_text import speakable

_ROOT = Path(__file__).resolve().parent.parent
_URI = "http://127.0.0.1:8888/callback"


@pytest.fixture
def setup(monkeypatch):
    saved = {}
    monkeypatch.setattr(credentials, "set_credential",
                        lambda s, k, v: saved.__setitem__(k, v))
    monkeypatch.setattr(credentials, "get_credential", lambda s, k: None)
    monkeypatch.setattr(pending_handlers, "open_setup_page", lambda url: None)

    def arm(step):
        actions.pending_oauth_setup.set(
            {"service": "demo", "auth_url": "https://a.example/auth",
             "token_url": "https://a.example/token", "scopes": "",
             "redirect_uri": _URI, "original_goal": "play a song", "step": step},
            principal=LOCAL_PRINCIPAL)

    def say(text):
        return asyncio.run(pending_handlers.handle_pending_oauth_setup(text))

    yield arm, say, saved
    actions.pending_oauth_setup.clear()


def test_what_is_pasted_during_setup_is_never_written_down(setup):
    arm, _, _ = setup
    arm("client_secret")
    assert actions.pending_oauth_setup.sensitive_input
    assert sensitive_input.loggable("abcdef0123456789") == sensitive_input.PLACEHOLDER


def test_each_step_gets_its_own_time(setup):
    arm, say, _ = setup
    arm("client_id")
    state = actions.pending_oauth_setup
    assert state.timeout >= 600
    state._ts = time.time() - (state.timeout - 5)
    say("abcdef0123456789")
    assert state.age < 5


@pytest.mark.parametrize("step", ["has_app", "client_id", "client_secret", "auth_code"])
def test_setup_can_be_called_off_at_any_step(setup, step):
    arm, say, saved = setup
    arm(step)
    assert "cancel" in say("cancel").lower()
    assert not actions.pending_oauth_setup.active and saved == {}


@pytest.mark.parametrize("step", ["client_id", "client_secret", "auth_code"])
def test_a_sentence_is_not_taken_for_a_key(setup, step):
    arm, say, saved = setup
    arm(step)
    reply = say("what is the weather today")
    assert saved == {} and "cancel" in reply
    assert actions.pending_oauth_setup.payload["step"] == step


def test_the_address_to_register_is_the_one_that_will_be_sent(setup):
    arm, say, _ = setup
    arm("has_app")
    actions.pending_oauth_setup.payload["redirect_uri"] = "http://127.0.0.1:9999/back"
    reply = say("no")
    assert "http://127.0.0.1:9999/back" in reply
    # Shown to be copied, not read out.
    assert "9999" not in speakable(reply) and "shown in the chat" in speakable(reply)


def test_setup_is_armed_with_a_numeric_loopback_address(monkeypatch):
    from assistant import code_executor
    from assistant.actions import da_handlers
    from assistant.actions.planner import planner

    async def _run(**kw):
        return ("__NEEDS_OAUTH__|demo|https://a.example/auth|https://a.example/t|x|"
                "http://localhost:8888/callback")

    monkeypatch.setattr(code_executor, "execute_code_task", _run)
    monkeypatch.setattr(planner, "needs_planning", lambda goal: False)
    try:
        asyncio.run(da_handlers.handle_code_executor({"goal": "play a song"}, ""))
        assert actions.pending_oauth_setup._payload["redirect_uri"] == _URI
    finally:
        actions.pending_oauth_setup.clear()


@pytest.mark.parametrize("uri", ["https://example.org/localhost", _URI,
                                 "http://localhost.example.org/cb"])
def test_other_addresses_are_left_alone(uri):
    from assistant.actions.da_handlers import _numeric_loopback

    assert _numeric_loopback(uri) == uri


def test_a_private_reply_does_not_show_its_mood_tag():
    src = (_ROOT / "assistant" / "main.py").read_text(encoding="utf-8")
    start = src.index("A secret takes none of the ordinary pipeline")
    private = src[start:src.index("`!r`, not hand-written quotes", start)]
    assert private.index("parse_emotion_tag(resp)") < private.index("tts.speak(resp")


def test_an_unreadable_classifier_reply_is_not_logged_with_its_secrets(caplog):
    token = "Ab3_xY9-" * 12
    with caplog.at_level(logging.WARNING, logger="intent"):
        intent._parse_intent_response('{"intent": "x", "goal": "' + token, "hi")
    assert "No JSON found" in caplog.text and token[:24] not in caplog.text


@pytest.mark.parametrize("text", [
    "I've got the authorization code and exchanged it for an access token.",
    "Demo authentication is complete and saved.",
    "Authorization was successful.",
    "I've connected your account.",
    "I'm now logged in.",
])
def test_a_chat_reply_cannot_claim_a_login_happened(text):
    assert claims.claims_an_effect(text, "small_talk")


@pytest.mark.parametrize("text", [
    "Once authentication is complete, you can play music.",
    "The server exchanges the code for an access token.",
    "I've connected the dots for you.",
    "Is the setup complete?",
])
def test_talking_about_logins_is_still_allowed(text):
    assert not claims.claims_an_effect(text, "small_talk")


def test_the_code_writer_is_told_to_check_what_it_picked():
    from assistant.code_executor.prompts import _CODE_GEN_SYSTEM_PROMPT_TIER2 as rules

    rules = " ".join(rules.split())
    assert "Never take the first search result unchecked" in rules
    assert "print the name of what was actually picked" in rules
