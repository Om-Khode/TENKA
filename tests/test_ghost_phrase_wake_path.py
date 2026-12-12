"""A phrase Whisper invents from noise is not a command, on any path.

After the wake word or the talk key, "Thank you." used to go to the assistant as
if it had been said. The microphone, the transcriber and the speaker are replaced.
"""

import asyncio
import queue
import types

import pytest

import assistant.main as main_mod


class _Bridge:
    async def send_command(self, *a, **k):
        pass


@pytest.fixture
def wake_path(monkeypatch):
    spoken, queued = [], queue.Queue()

    async def speak(text, bridge=None, **k):
        spoken.append(text)

    monkeypatch.setattr(main_mod, "recorder", types.SimpleNamespace(stop=lambda: [0.0]))
    monkeypatch.setattr(main_mod, "_wake_listener", None)
    monkeypatch.setattr(main_mod, "_input_queue", queued)
    monkeypatch.setattr(main_mod.tts, "speak", speak)
    monkeypatch.setattr(main_mod.config, "SPEAKER_VERIFY_ENABLED", False)
    return spoken, queued


def _run(monkeypatch, heard):
    monkeypatch.setattr(main_mod, "transcribe", lambda audio: heard)
    asyncio.run(asyncio.wait_for(main_mod.run_pipeline(_Bridge(), from_wake_word=True), 5))


@pytest.mark.parametrize("heard", [
    "Thank you.", "thank you for watching", "You", "Bye.", "  Thanks!  ", "...",
])
def test_a_made_up_phrase_is_not_sent_on(wake_path, monkeypatch, heard):
    spoken, queued = wake_path
    _run(monkeypatch, heard)
    assert queued.empty(), "a ghost phrase reached the assistant as a command"
    assert spoken == ["I didn't catch that. Could you try again?"]


@pytest.mark.parametrize("heard", [
    "open calculator", "thank you for opening it", "yes", "no", "what time is it",
])
def test_a_real_command_still_goes_through(wake_path, monkeypatch, heard):
    spoken, queued = wake_path
    _run(monkeypatch, heard)
    assert queued.get_nowait()[1] == heard
    assert not spoken


@pytest.mark.parametrize("text, ghost", [
    ("Thank you.", True), ("thank you for watching", True), ("", True), (" ... ", True),
    ("thank you very much", False), ("open notepad", False),
])
def test_the_helper_agrees_with_both_paths(text, ghost):
    assert main_mod._is_ghost_phrase(text) is ghost


def test_the_follow_up_listen_still_drops_a_ghost_phrase(monkeypatch):
    monkeypatch.setattr(main_mod, "recorder", types.SimpleNamespace(is_recording=False))
    monkeypatch.setattr(main_mod, "record_until_silence", lambda seconds: ([0.0], 2.0))
    monkeypatch.setattr(main_mod.config, "SPEAKER_VERIFY_ENABLED", False)
    for heard, expected in (("Thank you.", ("", None)), ("open notepad", "open notepad")):
        monkeypatch.setattr(main_mod, "transcribe", lambda audio, h=heard: h)
        got = asyncio.run(asyncio.wait_for(main_mod._follow_up_listen(), 5))
        assert (got == expected) if isinstance(expected, tuple) else (got[0] == expected)
