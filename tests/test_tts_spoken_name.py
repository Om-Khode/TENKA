"""The assistant's name is spoken as a word, not spelled out.

Live (2026-12-09): the voice said "T E N K A". The phonemizer reads an all-caps
word letter by letter and reads the same word in title case as a word.
"""
from __future__ import annotations

import pytest

from assistant import config
from assistant.io.audio import tts


@pytest.fixture
def named(monkeypatch):
    def _set(name):
        monkeypatch.setattr(config, "ASSISTANT_NAME", name)
    return _set


def test_an_all_caps_name_is_spoken_in_title_case(named):
    named("TENKA")
    assert tts._preprocess_for_speech("I'm TENKA, your companion.") \
        == "I'm Tenka, your companion."


def test_every_occurrence_and_only_whole_words(named):
    named("TENKA")
    out = tts._preprocess_for_speech("TENKA here. Ask TENKA. TENKAS stay.")
    assert out == "Tenka here. Ask Tenka. TENKAS stay."


def test_a_short_all_caps_name_stays_letters(named):
    """"DJ" and "AI" are meant as letters; only longer names read as words."""
    named("DJ")
    assert tts._preprocess_for_speech("Hi, DJ here.") == "Hi, DJ here."


def test_a_name_in_any_other_casing_is_left_alone(named):
    """Mixed or lower case is the owner's choice and already reads as a word."""
    named("Luna")
    assert tts._preprocess_for_speech("Luna here.") == "Luna here."
    named("McKay")
    assert tts._preprocess_for_speech("McKay here.") == "McKay here."


def test_it_follows_the_configured_name_not_a_hardcoded_one(named):
    """THE rule: nothing here may know the project's own name."""
    named("ZORBLAX")
    assert tts._preprocess_for_speech("ZORBLAX ready, TENKA not.") \
        == "Zorblax ready, TENKA not."


def test_the_streaming_path_uses_the_same_preprocessing():
    """Both speech paths must go through `_preprocess_for_speech`, or the fix
    holds for one and not the other."""
    import inspect
    from assistant.io.audio import streaming
    src = inspect.getsource(streaming)
    assert "_preprocess_for_speech(" in src
    assert "_preprocess_for_speech(" in inspect.getsource(tts.speak)
