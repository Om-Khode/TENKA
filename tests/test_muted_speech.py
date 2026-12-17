"""test_muted_speech.py — a reply nobody can hear is not synthesised or animated.

All-stub. Speech synthesis, playback, the status bus and the Unity bridge are
fakes: nothing is played. The notch runs on Qt's offscreen platform.

Run: py -3.11 -m pytest tests/test_muted_speech.py -q
"""

from __future__ import annotations

import asyncio
import os

os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["QT_QUICK_BACKEND"] = "software"

import numpy as np
import pytest

from assistant import config
from assistant.io.audio import playback, streaming, tts
from assistant.io.status_broadcaster import status
from assistant.io.ui_bus import ui_bus

SILENT = [(True, 1.0), (False, 0.0)]        # muted, or volume turned to nothing


class Bridge:
    def __init__(self):
        self.sent = []

    async def send_command(self, name, **kwargs):
        self.sent.append((name, kwargs.get("value", kwargs.get("text"))))


@pytest.fixture
def rig(monkeypatch):
    seen = {"synth": [], "played": 0, "phases": [], "replies": []}

    def synthesize(pipeline, text, voice, speed):
        seen["synth"].append(text)
        return np.zeros(2400, dtype=np.float32)

    def play(audio, sr, **kwargs):
        seen["played"] += 1

    for module in (tts, streaming):
        monkeypatch.setattr(module, "synthesize", synthesize)
        monkeypatch.setattr(module, "_pipeline", object())
    monkeypatch.setattr(playback, "play", play)
    monkeypatch.setattr(config, "VOCAL_VOICE_ENABLED", False, raising=False)
    monkeypatch.setattr(status, "set",
                        lambda phase, **kw: seen["phases"].append(phase.value))
    monkeypatch.setattr(tts, "_publish_reply", seen["replies"].append)
    monkeypatch.setattr(ui_bus, "reply",
                        lambda text, *a, **kw: seen["replies"].append(text))

    def volume(muted, level):
        monkeypatch.setattr(config, "TTS_MUTED", muted, raising=False)
        monkeypatch.setattr(config, "TTS_VOLUME", level, raising=False)

    seen["volume"] = volume
    return seen


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 20))


def speak(rig):
    bridge = Bridge()
    result = run(tts.speak("Here is your answer.", bridge))
    return result, bridge.sent


def stream(rig):
    async def tokens():
        for t in ("The first sentence is here. ", "And the second one follows it."):
            yield t

    bridge = Bridge()
    result = run(streaming.speak_streaming(tokens(), bridge))
    return result, bridge.sent


@pytest.mark.parametrize("muted,level", SILENT)
def test_nothing_is_synthesised_or_animated(rig, muted, level):
    rig["volume"](muted, level)
    result, sent = speak(rig)
    assert result is False
    assert rig["synth"] == [] and rig["played"] == 0
    assert "SPEAKING" not in rig["phases"] and rig["phases"][-1] == "IDLE"
    assert ("set_talking", True) not in sent
    assert rig["replies"] == ["Here is your answer."]
    assert [name for name, _ in sent] == ["show_subtitle"]


def test_an_audible_reply_is_spoken_as_before(rig):
    rig["volume"](False, 0.5)
    result, sent = speak(rig)
    assert result is True and rig["synth"] and rig["played"] == 1
    assert "SPEAKING" in rig["phases"] and ("set_talking", True) in sent


@pytest.mark.parametrize("muted,level", SILENT)
def test_a_streamed_reply_is_shown_and_not_synthesised(rig, muted, level):
    rig["volume"](muted, level)
    (ok, full), sent = stream(rig)
    assert ok is True and full.endswith("follows it.")
    assert rig["synth"] == [] and rig["played"] == 0
    assert "SPEAKING" not in rig["phases"] and rig["phases"][-1] == "IDLE"
    assert ("set_talking", True) not in sent
    assert rig["replies"][-1] == full.strip()
    assert [name for name, _ in sent].count("show_subtitle") == 2


def test_an_audible_stream_is_spoken_as_before(rig):
    rig["volume"](False, 1.0)
    (ok, _), sent = stream(rig)
    assert ok is True and len(rig["synth"]) == 2 and rig["played"] == 2
    assert "SPEAKING" in rig["phases"] and ("set_talking", True) in sent


# ─── The notch keeps an unspoken reply up long enough to read ────────────────

LONG = "This sentence is here to be read by a person. " * 8


@pytest.fixture
def notch():
    pytest.importorskip("PySide6")
    from PySide6.QtGui import QGuiApplication

    from assistant.io.overlay import bridge as mod

    app = QGuiApplication.instance() or QGuiApplication([])
    b = mod.NotchBridge()
    yield b, mod
    b._collapse_timer.stop()
    b._flash_timer.stop()
    assert app is not None


def exchange(b, *, spoken, text=LONG, reply_id="r1"):
    b.apply({"type": "user_said", "text": "read it"})
    b.apply({"type": "status", "phase": "THINKING"})
    b.apply({"type": "reply", "text": text, "reply_id": reply_id, "final": True})
    if spoken:
        b.apply({"type": "status", "phase": "SPEAKING"})
    b.apply({"type": "status", "phase": "IDLE"})


def test_a_spoken_reply_leaves_as_before(notch):
    b, mod = notch
    exchange(b, spoken=True)
    assert b._collapse_timer.isActive()
    assert b._collapse_timer.interval() == mod.VOICE_HOLD_MS


def test_an_unspoken_reply_stays_for_its_length(notch):
    b, mod = notch
    exchange(b, spoken=False)
    assert b._collapse_timer.isActive()
    assert b._collapse_timer.interval() == len(b._reply) * mod.READ_MS_PER_CHAR
    assert b._collapse_timer.interval() > mod.VOICE_HOLD_MS


@pytest.mark.parametrize("text,expect", [("Done.", "VOICE_HOLD_MS"),
                                         (LONG * 20, "READ_MAX_MS")])
def test_the_reading_time_has_a_floor_and_a_ceiling(notch, text, expect):
    b, mod = notch
    exchange(b, spoken=False, text=text)
    assert b._collapse_timer.interval() == getattr(mod, expect)


def test_a_newer_reply_gets_its_own_time(notch):
    b, mod = notch
    exchange(b, spoken=False, text="Done.")
    b.apply({"type": "reply", "text": LONG, "reply_id": "r2", "final": True})
    assert b._collapse_timer.interval() > mod.VOICE_HOLD_MS


def test_a_spoken_reply_after_a_silent_one_is_not_held(notch):
    b, mod = notch
    exchange(b, spoken=False)
    exchange(b, spoken=True, reply_id="r2")
    assert b._collapse_timer.interval() == mod.VOICE_HOLD_MS


def test_the_last_word_of_a_spoken_stream_does_not_hold_it(notch):
    """A streamed reply is published once more after the last sentence is said."""
    b, mod = notch
    b.apply({"type": "user_said", "text": "read it"})
    b.apply({"type": "reply", "text": "One.", "reply_id": "s", "final": False})
    b.apply({"type": "status", "phase": "SPEAKING"})
    b.apply({"type": "reply", "text": LONG, "reply_id": "s", "final": True})
    b.apply({"type": "status", "phase": "IDLE"})
    assert b._collapse_timer.interval() == mod.VOICE_HOLD_MS
