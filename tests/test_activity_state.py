"""Activity summary semantics: continuity, expiry, uncertainty, bad replies."""
import json

import pytest

from assistant.core import activity
from assistant.core.activity import ActivityStore, Reading, parse_reading


def reading(app="someapp", act="writing", topic="blue whales", guess=None, conf=0.9):
    return Reading(app, act, topic, guess, conf)


def reply(**over):
    body = {"activity": "writing", "topic": "whales", "guess": None, "confidence": 0.9}
    body.update(over)
    return json.dumps(body)


def parse(raw, min_confidence=0.6):
    return parse_reading("someapp", raw, min_confidence=min_confidence)


def state_after(first, second, gap=60.0):
    store = ActivityStore()
    store.update(first, now=100.0)
    store.update(second, now=100.0 + gap)
    return store.get(now=100.0 + gap, expiry_secs=600)


def test_same_activity_keeps_since_and_advances_observed_at():
    state = state_after(reading(), reading())
    assert (state.since, state.observed_at) == (100.0, 160.0)


def test_reworded_topic_sharing_a_word_continues():
    assert state_after(reading(), reading(topic="Whales migration")).since == 100.0


@pytest.mark.parametrize("second", [
    reading(act="reading"),
    reading(app="otherapp"),
    reading(topic="tax forms"),
    reading(topic=None),
])
def test_changed_activity_resets_since(second):
    assert state_after(reading(), second).since == 160.0


def test_two_topicless_readings_continue():
    assert state_after(reading(topic=None), reading(topic=None)).since == 100.0


def test_unknown_never_continues():
    unknown = reading(act="unknown", topic=None)
    assert state_after(unknown, unknown).since == 160.0


def test_expiry_counts_from_observed_at():
    store = ActivityStore()
    store.update(reading(), now=0.0)
    store.update(reading(), now=500.0)
    assert store.get(now=1099.0, expiry_secs=600) is not None
    assert store.get(now=1101.0, expiry_secs=600) is None


def test_reading_after_expiry_starts_a_new_since():
    store = ActivityStore()
    store.update(reading(), now=0.0, expiry_secs=600)
    store.update(reading(), now=700.0, expiry_secs=600)
    assert store.get(now=700.0, expiry_secs=600).since == 700.0


def test_none_reading_creates_and_refreshes_nothing():
    store = ActivityStore()
    store.update(None, now=0.0)
    assert store.get(now=0.0, expiry_secs=600) is None
    store.update(reading(), now=0.0)
    store.update(None, now=500.0)
    assert store.get(now=500.0, expiry_secs=600).observed_at == 0.0


def test_clear_forgets():
    store = ActivityStore()
    store.update(reading(), now=0.0)
    store.clear()
    assert store.get(now=0.0, expiry_secs=600) is None


def test_good_reply_parses():
    got = parse(reply(guess="a documentary"))
    assert got == Reading("someapp", "writing", "whales", "a documentary", 0.9)


def test_code_fenced_reply_parses():
    assert parse("```json\n" + reply() + "\n```").topic == "whales"


def test_low_confidence_is_unknown():
    got = parse(reply(confidence=0.3, guess="x"))
    assert (got.activity, got.topic, got.guess) == ("unknown", None, None)


@pytest.mark.parametrize("raw", [
    None, "", "not json", "[1]", "__LLM_UNAVAILABLE__",
    reply(activity="napping"), reply(activity=3),
    reply(confidence="high"), reply(confidence=1.5), reply(confidence=True),
    reply(topic=["a"]), reply(guess=5),
    json.dumps({"activity": "writing"}),
])
def test_malformed_reply_is_rejected(raw):
    assert parse(raw) is None


def test_secret_shaped_topic_is_redacted_and_capped():
    secret = "sk-proj-Ab3dEf6hIj9kLmN2pQrS5tUvW8xYz1234567890"
    got = parse(reply(topic="password " + secret, guess="g" * 5 + " word" * 40))
    assert secret not in got.topic
    assert len(got.guess) <= 60


def test_redaction_failure_drops_topic_and_guess(monkeypatch):
    def boom(_):
        raise RuntimeError("redactor down")
    monkeypatch.setattr(activity, "redact_secrets_strict", boom)
    got = parse(reply(guess="a documentary"))
    assert (got.activity, got.topic, got.guess) == ("writing", None, None)
