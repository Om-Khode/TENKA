"""test_ducking.py — other programs' sound is lowered while TENKA listens.

All-stub. The sound sessions and the microphone are fakes: no volume is read or
changed and nothing is recorded.

Run: py -3.11 -m pytest tests/test_ducking.py -q
"""

from __future__ import annotations

import os

import numpy as np
import pytest

from assistant import config
from assistant.io.audio import ducking, stt


class Volume:
    def __init__(self, level):
        self.level, self.sets = level, []

    def GetMasterVolume(self):
        return self.level

    def SetMasterVolume(self, level, context):
        self.level = level
        self.sets.append(level)


class Session:
    def __init__(self, level=0.8, pid=1234, state=1):
        self.ProcessId, self.State = pid, state
        self.SimpleAudioVolume = Volume(level)

    @property
    def level(self):
        return self.SimpleAudioVolume.level


@pytest.fixture
def sessions(monkeypatch):
    found = [Session()]
    monkeypatch.setattr(ducking, "_sessions", lambda: list(found))
    monkeypatch.setattr(config, "DUCK_LEVEL", 0.25, raising=False)
    yield found
    ducking.release_all()
    ducking.wait()


def settled():
    assert ducking.wait(), "the sound thread did not answer"


def test_sound_is_lowered_and_put_back(sessions):
    ducking.duck()
    settled()
    assert sessions[0].level == pytest.approx(0.2)
    ducking.restore()
    settled()
    assert sessions[0].level == pytest.approx(0.8)


@pytest.mark.parametrize("other", [
    Session(pid=os.getpid()),         # her own voice
    Session(pid=0),                   # system sounds
    Session(state=0),                 # nothing playing
    Session(level=0.0),
], ids=["own", "system", "silent", "zero"])
def test_what_is_left_alone(sessions, other):
    sessions.append(other)
    ducking.duck()
    settled()
    assert other.SimpleAudioVolume.sets == []
    assert sessions[0].level == pytest.approx(0.2)


def test_one_program_that_cannot_be_read_does_not_stop_the_rest(sessions):
    class Broken:
        ProcessId, State = 5, 1

        @property
        def SimpleAudioVolume(self):
            raise OSError("zz")

    sessions.insert(0, Broken())
    ducking.duck()
    settled()
    assert sessions[1].level == pytest.approx(0.2)


def test_listening_twice_at_once_lowers_once_and_waits_for_both(sessions):
    ducking.duck()
    ducking.duck()
    ducking.restore()
    settled()
    assert sessions[0].level == pytest.approx(0.2)
    ducking.restore()
    settled()
    assert sessions[0].level == pytest.approx(0.8)
    assert len(sessions[0].SimpleAudioVolume.sets) == 2


def test_a_restore_nobody_asked_for_does_not_upset_the_count(sessions):
    ducking.restore()
    ducking.duck()
    settled()
    assert sessions[0].level == pytest.approx(0.2)


def test_a_volume_the_user_moved_is_left_where_they_put_it(sessions):
    ducking.duck()
    settled()
    sessions[0].SimpleAudioVolume.level = 0.6
    ducking.restore()
    settled()
    assert sessions[0].level == 0.6


def test_it_comes_back_even_if_listening_never_ends(sessions, monkeypatch):
    monkeypatch.setattr(ducking, "_LIMIT_SECS", 0.05)
    ducking.duck()
    settled()
    ducking._timer.join(2)
    settled()
    assert sessions[0].level == pytest.approx(0.8)


def test_it_comes_back_on_exit(sessions):
    ducking.duck()
    ducking._at_exit()
    assert sessions[0].level == pytest.approx(0.8)


def test_a_level_of_one_turns_it_off(sessions, monkeypatch):
    monkeypatch.setattr(config, "DUCK_LEVEL", 1.0, raising=False)
    ducking.duck()
    settled()
    ducking.restore()
    assert sessions[0].SimpleAudioVolume.sets == []


# ─── Where it happens ────────────────────────────────────────────────────────


@pytest.fixture
def calls(monkeypatch):
    seen = []
    monkeypatch.setattr(ducking, "duck", lambda: seen.append("duck"))
    monkeypatch.setattr(ducking, "restore", lambda: seen.append("restore"))
    return seen


class Stream:
    def __init__(self, fail=None, **kw):
        self.fail = fail

    def start(self):
        pass

    def stop(self):
        if self.fail == "stop":
            raise OSError("zz")

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, n):
        if self.fail == "read":
            raise OSError("zz")
        return np.zeros((n, 1), dtype="float32"), False


def microphone(monkeypatch, fail=None):
    def open_stream(**kw):
        if fail == "open":
            raise OSError("no microphone")
        return Stream(fail)

    monkeypatch.setattr(stt.sd, "InputStream", open_stream)
    monkeypatch.setattr(stt, "_publish_mic", lambda on: None)


def test_holding_to_talk_lowers_and_restores(monkeypatch, calls):
    microphone(monkeypatch)
    recorder = type(stt.recorder)()
    recorder.start()
    assert calls == ["duck"]
    recorder.stop()
    assert calls == ["duck", "restore"]


def test_a_microphone_that_will_not_open_lowers_nothing(monkeypatch, calls):
    microphone(monkeypatch, fail="open")
    with pytest.raises(OSError):
        type(stt.recorder)().start()
    assert calls == []


def test_a_microphone_that_fails_to_close_still_restores(monkeypatch, calls):
    microphone(monkeypatch, fail="stop")
    recorder = type(stt.recorder)()
    recorder.start()
    with pytest.raises(OSError):
        recorder.stop()
    assert calls == ["duck", "restore"]


@pytest.mark.parametrize("fail", [None, "read"])
def test_listening_for_a_follow_up_lowers_and_restores(monkeypatch, calls, fail):
    microphone(monkeypatch, fail=fail)
    stt.record_until_silence(max_seconds=0.01)
    assert calls == ["duck", "restore"]
