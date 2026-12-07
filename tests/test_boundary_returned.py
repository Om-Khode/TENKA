"""`returned`: one boundary per real absence, never from TENKA's own input."""
import ctypes

from assistant.core.boundary import ReturnDetector
from assistant.io.input_idle import seconds_since_any_input


def tick(d, now, idle, key=None, app="editor", snap=True, media=False):
    return d.tick(now=now, idle_secs=idle, key_secs=key, front_app=app, has_snapshot=snap,
                  media_playing=media)


def awake(d, start, end, last_input, **kw):
    """Tick every 100 s from start to end with no input since `last_input`."""
    return [b for t in range(start, end + 1, 100)
            if (b := tick(d, t, t - last_input, key=t - last_input, **kw))]


def left(**kw):
    d = ReturnDetector()
    tick(d, 0, 0, key=0)
    assert awake(d, 100, 1500, 0, **kw) == []
    return d


def test_one_boundary_per_absence():
    d = left()
    b = tick(d, 1505, 2, key=2)
    assert b is not None and b.kind == "returned" and b.context["away_secs"] == 1505
    assert tick(d, 1510, 1, key=1) is None


def test_short_idle_is_not_an_absence():
    d = ReturnDetector()
    tick(d, 0, 0, key=0)
    assert awake(d, 100, 1100, 0) == []
    assert tick(d, 1105, 1, key=1) is None


def test_context_is_what_was_true_before_leaving():
    d = ReturnDetector()
    tick(d, 0, 0, key=0, app="editor", snap=True)
    awake(d, 100, 1500, 0, app="lockscreen", snap=False)
    b = tick(d, 1505, 2, key=2, app="browser", snap=False)
    assert (b.context["front_app"], b.context["had_snapshot"]) == ("editor", True)


def test_a_gap_between_ticks_counts_as_absence():
    d = ReturnDetector()
    tick(d, 0, 0, key=0)
    b = tick(d, 5000, 3, key=3)   # slept, woke, typed before the next tick
    assert b is not None and b.context["away_secs"] == 5000
    assert b.context["front_app"] == "editor"


def test_synthetic_input_is_not_a_return_and_a_real_key_is():
    d = left()
    # Her own typing and clicking resets the system idle timer, even between
    # ticks, but the keyboard clock ignores it.
    assert tick(d, 1505, 1, key=1505) is None
    assert tick(d, 1510, 0, key=1510) is None
    assert tick(d, 1605, 2, key=2) is not None


def test_no_keyboard_clock_never_concludes():
    d = left()
    assert tick(d, 1505, 1, key=None) is None


def test_unknown_idle_never_declares_an_absence():
    d = ReturnDetector()
    tick(d, 0, 0, key=0)
    for t in range(100, 1101, 100):
        tick(d, t, None, key=t)
    assert tick(d, 1105, 1, key=1) is None


def test_record_says_media_was_playing_when_they_went_quiet():
    # Watching hands-off looks like leaving; the record must tell them apart.
    d = left(media=True)
    assert tick(d, 1505, 2, key=2, media=False).context["media_playing"] is True
    d = left(media=False)
    assert tick(d, 1505, 2, key=2, media=True).context["media_playing"] is False


def test_media_state_before_a_sleep_is_the_one_kept():
    d = ReturnDetector()
    tick(d, 0, 0, key=0, media=True)
    assert tick(d, 5000, 3, key=3, media=False).context["media_playing"] is True


class _Kernel:
    def __init__(self, now_ms):
        self.now_ms = now_ms

    def GetTickCount(self):
        return self.now_ms


class _User:
    def __init__(self, last_ms, ok=1):
        self.last_ms, self.ok = last_ms, ok

    def GetLastInputInfo(self, ref):
        ref._obj.dwTime = self.last_ms
        return self.ok


def test_idle_seconds():
    assert seconds_since_any_input(_User(1000), _Kernel(6000)) == 5.0


def test_tick_count_wraparound():
    assert seconds_since_any_input(_User(0xFFFFFFFF - 999), _Kernel(1000)) == 2.0


def test_api_failure_is_unknown():
    assert seconds_since_any_input(_User(0, ok=0), _Kernel(1)) is None
    assert seconds_since_any_input(object(), object()) is None
