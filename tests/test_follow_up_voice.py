"""A follow-up reply runs with full local grants, so it passes the same voice
check as the command that opened the conversation.

The microphone, the transcriber and the voice model are all replaced.
"""

import asyncio
import types

import pytest

import assistant.main as main_mod


@pytest.fixture
def mic(monkeypatch):
    monkeypatch.setattr(main_mod, "recorder",
                        types.SimpleNamespace(is_recording=False))
    monkeypatch.setattr(main_mod, "record_until_silence",
                        lambda seconds: ([0.0], 2.0))
    monkeypatch.setattr(main_mod, "transcribe", lambda audio: "delete my notes")
    monkeypatch.setattr(main_mod.config, "SPEAKER_VERIFY_ENABLED", True)


def _voice(monkeypatch, *, enrolled, owner):
    checked = []

    def verify(audio):
        checked.append(audio)
        return {"is_owner": owner, "score": 0.1, "threshold": 0.5, "method": "centroid"}

    monkeypatch.setattr(main_mod.speaker_verify, "is_enrolled", lambda: enrolled)
    monkeypatch.setattr(main_mod.speaker_verify, "verify", verify)
    return checked


def _listen():
    return asyncio.run(asyncio.wait_for(main_mod._follow_up_listen(), 5))


def test_another_voice_is_ignored(mic, monkeypatch):
    checked = _voice(monkeypatch, enrolled=True, owner=False)
    assert _listen() == ("", None)
    assert checked, "the voice was never checked"


def test_the_owners_voice_is_heard(mic, monkeypatch):
    _voice(monkeypatch, enrolled=True, owner=True)
    assert _listen()[0] == "delete my notes"


def test_without_a_voiceprint_nothing_changes(mic, monkeypatch):
    checked = _voice(monkeypatch, enrolled=False, owner=False)
    assert _listen()[0] == "delete my notes"
    assert not checked
