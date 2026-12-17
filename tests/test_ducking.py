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
from assistant.io.audio import ducking, playback, stt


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
    monkeypatch.setattr(config, "DUCK_MODE", "when_either_talks", raising=False)
    monkeypatch.setattr(ducking, "_GRACE_SECS", 0.0, raising=False)
    yield found
    ducking.release_all()
    ducking.wait()


def settled():
    assert ducking.wait(), "the sound thread did not answer"


def test_sound_is_lowered_and_put_back(sessions):
    token = ducking.duck()
    settled()
    assert sessions[0].level == pytest.approx(0.2)
    ducking.restore(token)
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
    first = ducking.duck()
    second = ducking.duck("speaking")
    ducking.restore(first)
    ducking.restore(first)          # twice by the same one counts once
    settled()
    assert sessions[0].level == pytest.approx(0.2)
    ducking.restore(second)
    settled()
    assert sessions[0].level == pytest.approx(0.8)
    assert len(sessions[0].SimpleAudioVolume.sets) == 2


def test_a_restore_nobody_asked_for_does_not_upset_the_count(sessions):
    ducking.restore(None)
    ducking.restore(object())
    ducking.duck()
    settled()
    assert sessions[0].level == pytest.approx(0.2)


def test_a_volume_the_user_moved_is_left_where_they_put_it(sessions):
    token = ducking.duck()
    settled()
    sessions[0].SimpleAudioVolume.level = 0.6
    ducking.restore(token)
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
    token = ducking.duck()
    settled()
    ducking.restore(token)
    assert token is None and sessions[0].SimpleAudioVolume.sets == []


@pytest.mark.parametrize("mode,reason,lowered", [
    ("off", "listening", False),
    ("off", "speaking", False),
    ("when_you_talk", "listening", True),
    ("when_you_talk", "speaking", False),
    ("when_either_talks", "listening", True),
    ("when_either_talks", "speaking", True),
])
def test_the_setting_decides_when(sessions, monkeypatch, mode, reason, lowered):
    monkeypatch.setattr(config, "DUCK_MODE", mode)
    ducking.duck(reason)
    settled()
    assert bool(sessions[0].SimpleAudioVolume.sets) is lowered


def test_a_short_gap_between_two_sentences_does_not_bounce_the_volume(sessions, monkeypatch):
    monkeypatch.setattr(ducking, "_GRACE_SECS", 30.0)
    ducking.restore(ducking.duck("speaking"))
    settled()
    assert sessions[0].level == pytest.approx(0.2)      # not back yet
    pending = ducking._grace
    token = ducking.duck("speaking")
    # The first pause is called off, or it would cut the next one short.
    assert pending.finished.is_set() and ducking._grace is None
    ducking.restore(token)
    settled()
    assert sessions[0].SimpleAudioVolume.sets == [pytest.approx(0.2)]
    ducking.release_all()                               # exit cannot wait for it
    settled()
    assert sessions[0].level == pytest.approx(0.8)


def test_it_comes_back_after_the_gap(sessions, monkeypatch):
    monkeypatch.setattr(ducking, "_GRACE_SECS", 0.05)
    ducking.restore(ducking.duck())
    ducking._grace.join(2)
    settled()
    assert sessions[0].level == pytest.approx(0.8)


def test_other_tests_cannot_turn_down_real_programs():
    """conftest switches it off; `.env` must not switch it back on."""
    assert os.environ["DUCK_LEVEL"] == "1"


# ─── Where it happens ────────────────────────────────────────────────────────


@pytest.fixture
def calls(monkeypatch):
    seen = []
    def duck(reason="listening"):
        seen.append(f"duck {reason}")
        return reason

    monkeypatch.setattr(ducking, "duck", duck)
    monkeypatch.setattr(ducking, "restore",
                        lambda token: seen.append(f"restore {token}") if token else None)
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
    assert calls == ["duck listening"]
    recorder.stop()
    assert calls == ["duck listening", "restore listening"]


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
    assert calls == ["duck listening", "restore listening"]


@pytest.mark.parametrize("fail", [None, "read"])
def test_listening_for_a_follow_up_lowers_and_restores(monkeypatch, calls, fail):
    microphone(monkeypatch, fail=fail)
    stt.record_until_silence(max_seconds=0.01)
    assert calls == ["duck listening", "restore listening"]


# ─── While she talks ─────────────────────────────────────────────────────────


class Speaker:
    def __init__(self, fail=False, **kw):
        if fail:
            raise OSError("no speaker")
        self.done = kw["finished_callback"]

    def start(self):
        self.done()

    def abort(self):
        pass

    def close(self):
        pass


def say(monkeypatch, fail=False, muted=False, volume=1.0, stopped=False):
    monkeypatch.setattr(playback.sd, "OutputStream",
                        lambda **kw: Speaker(fail, **kw))
    monkeypatch.setattr(config, "TTS_MUTED", muted, raising=False)
    monkeypatch.setattr(config, "TTS_VOLUME", volume, raising=False)
    since = playback.mark() - (1 if stopped else 0)
    playback.play(np.zeros(8, dtype="float32"), 16000, since=since)


def test_speaking_lowers_and_restores(monkeypatch, calls):
    say(monkeypatch)
    assert calls == ["duck speaking", "restore speaking"]


def test_a_speaker_that_fails_still_restores(monkeypatch, calls):
    with pytest.raises(OSError):
        say(monkeypatch, fail=True)
    assert calls == ["duck speaking", "restore speaking"]


@pytest.mark.parametrize("silent", [
    {"muted": True}, {"volume": 0.0}, {"stopped": True},
], ids=["muted", "volume-zero", "stopped"])
def test_nothing_is_lowered_for_speech_nobody_hears(monkeypatch, calls, silent):
    say(monkeypatch, **silent)
    assert calls == []


# ─── The setting ─────────────────────────────────────────────────────────────


@pytest.fixture
def db(tmp_path):
    from assistant import settings
    from assistant.storage.db import _reset_for_testing, init_db

    _reset_for_testing()
    settings._repo = None
    init_db(tmp_path / "t.db")
    settings.init_settings_db()
    config.reload_runtime_settings()
    yield
    _reset_for_testing()
    settings._repo = None
    config.reload_runtime_settings()


def test_it_is_a_row_in_quick_settings_and_saving_it_applies_at_once(db):
    from assistant.quick_settings import default_quick_settings

    panel = default_quick_settings()
    row = next(r for r in panel.rows() if r["key"] == "duck_mode")
    assert row["control"] == "choice" and row["value"] == "when_either_talks"
    assert list(row["choices"]) == ["off", "when_you_talk", "when_either_talks"]
    assert panel.save("duck_mode", "off")["saved"] is True
    assert config.DUCK_MODE == "off"
    assert panel.save("duck_mode", "loud")["saved"] is False
