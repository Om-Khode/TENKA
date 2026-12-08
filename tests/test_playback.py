"""All speech plays through one player that stops itself (KI-44).

`stop()` used to be `sd.stop()` from another thread while the player was inside
PortAudio, which could end the process. A fake stream records which thread
touches it; no real audio device is opened.

Run with:  py -3.11 -m pytest tests/test_playback.py -v
"""
import asyncio
import pathlib
import sys
import threading
import time

import numpy as np
import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from assistant.io.audio import playback  # noqa: E402

_AUDIO = np.ones(4800, dtype=np.float32)


class _Stream:
    """Plays nothing. Pulls blocks from the callback on its own thread."""

    instances: list = []

    def __init__(self, *, callback, finished_callback, **kw):
        self.callback, self.finished = callback, finished_callback
        self.heard: list = []
        self.calls: list = []
        self.gate = threading.Event()
        self.gate.set()
        self._halt = threading.Event()
        _Stream.instances.append(self)

    def _run(self):
        while not self._halt.is_set():
            self.gate.wait(1)
            block = np.zeros((480, 1), dtype=np.float32)
            try:
                self.callback(block, 480, None, None)
            except playback.sd.CallbackStop:
                self.heard.append(block.copy())
                break
            self.heard.append(block.copy())
            time.sleep(0.005)
        self.finished()

    def _note(self, name):
        self.calls.append((name, threading.get_ident()))

    def start(self):
        self._note("start")
        threading.Thread(target=self._run, daemon=True).start()

    def abort(self):
        self._note("abort")
        self._halt.set()

    def close(self):
        self._note("close")
        self._halt.set()


@pytest.fixture(autouse=True)
def fake_audio(monkeypatch):
    _Stream.instances = []
    monkeypatch.setattr(playback.sd, "OutputStream", _Stream)

    def _forbidden(*a, **k):
        raise AssertionError("a global PortAudio call")

    for name in ("play", "stop", "wait"):
        monkeypatch.setattr(playback.sd, name, _forbidden)


def test_it_plays_to_the_end():
    playback.play(_AUDIO, 24000, since=playback.mark())
    (stream,) = _Stream.instances
    assert sum(float(b.sum()) for b in stream.heard) == pytest.approx(4800)


def test_a_stop_before_playing_means_it_is_never_heard():
    since = playback.mark()
    playback.stop()
    playback.play(_AUDIO, 24000, since=since)
    assert _Stream.instances == []


def test_an_earlier_stop_does_not_silence_the_next_reply():
    playback.stop()
    playback.play(_AUDIO, 24000, since=playback.mark())
    assert len(_Stream.instances) == 1


def test_a_stop_mid_play_is_carried_out_by_the_playing_thread():
    long_audio = np.ones(24000 * 20, dtype=np.float32)
    since = playback.mark()
    player = threading.Thread(
        target=playback.play, args=(long_audio, 24000), kwargs={"since": since})
    player.start()
    time.sleep(0.05)
    playback.stop()
    player.join(5)
    assert not player.is_alive()
    (stream,) = _Stream.instances
    assert {name for name, _ in stream.calls} == {"start", "abort", "close"}
    assert {ident for _, ident in stream.calls} == {player.ident}


@pytest.mark.asyncio
async def test_stop_streaming_makes_no_portaudio_call():
    from assistant.io.audio import streaming

    before = playback.mark()
    await streaming.stop_streaming()  # a global sd call would raise here
    assert playback.mark() > before


def test_stop_streaming_source_has_no_global_stop():
    src = (_ROOT / "assistant" / "io" / "audio" / "streaming.py").read_text(
        encoding="utf-8")
    assert "sd.stop()\n" not in src.split("async def stop_streaming")[1]


def test_one_shot_speech_uses_the_same_player():
    src = (_ROOT / "assistant" / "io" / "audio" / "tts.py").read_text(
        encoding="utf-8")
    assert "sd.play(" not in src and "playback.play" in src


@pytest.mark.asyncio
async def test_a_turn_carries_its_mark_and_leaves_none_behind(monkeypatch):
    from assistant import main
    from assistant.brain import turn as brain_turn

    seen = []

    async def _fake_run_turn(**kw):
        seen.append(playback.turn_mark.get())
        return None

    monkeypatch.setattr(brain_turn, "run_turn", _fake_run_turn)
    await asyncio.wait_for(main.process_text_from_queue("chat", "hi", None), 10)
    assert seen == [playback.mark()]
    assert playback.turn_mark.get() is None


# ─── Volume and mute ─────────────────────────────────────────────────────────

def _heard():
    (stream,) = _Stream.instances
    return sum(float(b.sum()) for b in stream.heard)


@pytest.mark.parametrize("muted,volume,expected", [
    (True, 1.0, 0.0), (False, 0.5, 2400.0), (False, 0.0, 0.0),
    (False, 1.0, 4800.0), (False, 7.0, 4800.0),
])
def test_mute_and_volume_scale_what_is_played(monkeypatch, muted, volume, expected):
    from assistant import config

    monkeypatch.setattr(config, "TTS_MUTED", muted, raising=False)
    monkeypatch.setattr(config, "TTS_VOLUME", volume, raising=False)
    playback.play(_AUDIO, 24000, since=playback.mark())
    assert _heard() == pytest.approx(expected)


def test_muting_mid_sentence_takes_effect_at_once(monkeypatch):
    from assistant import config

    monkeypatch.setattr(config, "TTS_MUTED", False, raising=False)
    monkeypatch.setattr(config, "TTS_VOLUME", 1.0, raising=False)
    real = _Stream._run

    def _mute_after_two(self):
        original = self.callback
        count = [0]

        def _cb(*a):
            if count[0] == 2:
                config.TTS_MUTED = True
            count[0] += 1
            return original(*a)

        self.callback = _cb
        real(self)

    monkeypatch.setattr(_Stream, "_run", _mute_after_two)
    playback.play(_AUDIO, 24000, since=playback.mark())
    (stream,) = _Stream.instances
    sums = [float(b.sum()) for b in stream.heard]
    assert sums[:2] == [480.0, 480.0] and set(sums[2:]) == {0.0}


# ─── Found in review ─────────────────────────────────────────────────────────

def test_new_speech_cuts_off_the_old():
    """One voice at a time: the old stream is aborted by its own thread."""
    long_audio = np.ones(24000 * 20, dtype=np.float32)
    first = threading.Thread(target=playback.play, args=(long_audio, 24000),
                             kwargs={"since": playback.mark()}, daemon=True)
    first.start()
    time.sleep(0.05)
    playback.play(_AUDIO, 24000, since=playback.mark())
    first.join(5)
    assert not first.is_alive()
    old, new = _Stream.instances
    assert ("abort", first.ident) in old.calls
    assert sum(float(b.sum()) for b in new.heard) == pytest.approx(4800)


def test_speech_that_is_already_stopped_cuts_off_nothing():
    since = playback.mark()
    playback.stop()
    long_audio = np.ones(24000 * 20, dtype=np.float32)
    first = threading.Thread(target=playback.play, args=(long_audio, 24000),
                             kwargs={"since": playback.mark()}, daemon=True)
    first.start()
    time.sleep(0.05)
    playback.play(_AUDIO, 24000, since=since)
    time.sleep(0.05)
    assert first.is_alive()
    playback.stop()
    first.join(5)


@pytest.mark.asyncio
async def test_a_dead_speaker_does_not_hang_a_streamed_reply(monkeypatch):
    from assistant.io.audio import streaming

    tried = []

    def _no_device(audio, sr):
        tried.append(1)
        raise OSError("no output device")

    monkeypatch.setattr(streaming, "_play_interruptible", _no_device)
    streaming._stop_event.clear()
    queue: asyncio.Queue = asyncio.Queue(maxsize=3)
    player = asyncio.create_task(streaming._audio_player(queue, None))
    for item in [("one", _AUDIO), ("two", _AUDIO), ("three", _AUDIO),
                 ("four", _AUDIO), ("five", _AUDIO), None]:
        await asyncio.wait_for(queue.put(item), 5)
    await asyncio.wait_for(player, 5)
    assert len(tried) == 5


def test_a_stopped_turn_is_known_to_have_been_stopped():
    token = playback.turn_mark.set(playback.mark())
    try:
        assert playback.stopped_this_turn() is False
        playback.stop()
        assert playback.stopped_this_turn() is True
    finally:
        playback.turn_mark.reset(token)


def test_stop_before_the_first_word_says_no_error():
    src = (_ROOT / "assistant" / "main.py").read_text(encoding="utf-8")
    head = src.split('await tts.speak("Sorry, something went wrong.", bridge)')[0]
    assert "stopped_this_turn()" in head[-300:]


@pytest.mark.asyncio
async def test_a_stopped_reply_is_shown_but_not_synthesised(monkeypatch):
    from assistant.io.audio import tts

    shown, made = [], []
    monkeypatch.setattr(tts, "_publish_reply", shown.append)
    monkeypatch.setattr(tts, "init_tts", lambda *a: made.append("init"))
    monkeypatch.setattr(tts, "_pipeline", lambda *a, **k: made.append("synth") or [])
    token = playback.turn_mark.set(playback.mark())
    try:
        playback.stop()
        played = await asyncio.wait_for(tts.speak("A long answer."), 10)
    finally:
        playback.turn_mark.reset(token)
    assert shown == ["A long answer."]
    assert made == [] and played is False
