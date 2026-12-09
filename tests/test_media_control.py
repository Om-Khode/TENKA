"""media_control: pause/resume through media sessions, no model and no window."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from assistant.automation import media_control as mc

PLAYING, PAUSED = 4, 5


class FakeSession:
    def __init__(self, app_id, status):
        self.source_app_user_model_id = app_id
        self.status = status
        self.calls = []

    def get_playback_info(self):
        return SimpleNamespace(playback_status=self.status)

    async def try_pause_async(self):
        self.calls.append("pause")
        self.status = PAUSED
        return True

    async def try_play_async(self):
        self.calls.append("play")
        self.status = PLAYING
        return True


def _provider(*sessions):
    async def get():
        return list(sessions)
    return get


def run(cmd, *sessions, names=None):
    async def _names():
        return names or {}
    return asyncio.run(asyncio.wait_for(
        mc.apply(cmd, _provider(*sessions), _names), 5))


@pytest.fixture(autouse=True)
def _clean():
    mc._paused.clear()
    yield
    mc._paused.clear()


def test_pause_stops_only_what_is_playing():
    a, b = FakeSession("firefox.exe", PLAYING), FakeSession("spotify.exe", PAUSED)
    assert run("pause", a, b) == "paused 1 media session"
    assert a.calls == ["pause"] and b.calls == []


def test_resume_restarts_only_what_pause_stopped():
    """The property that matters: a session the user paused themselves must stay
    paused. A resume that played "whatever is current" would start it."""
    ours, theirs = FakeSession("firefox.exe", PLAYING), FakeSession("spotify.exe", PAUSED)
    run("pause", ours, theirs)
    run("resume", ours, theirs)
    assert ours.calls == ["pause", "play"]
    assert theirs.calls == [], "resumed a session this module never paused"


def test_resume_without_a_prior_pause_does_nothing():
    s = FakeSession("firefox.exe", PAUSED)
    out = run("resume", s)
    assert s.calls == [] and "nothing of mine was paused" in out


def test_the_app_filter_limits_both_verbs():
    ff, sp = FakeSession("Firefox.exe", PLAYING), FakeSession("spotify.exe", PLAYING)
    run("pause firefox", ff, sp)
    assert ff.calls == ["pause"] and sp.calls == []
    run("resume spotify", ff, sp)          # spotify was never paused by us
    assert sp.calls == [] and ff.calls == ["pause"]


def test_nothing_playing_is_reported_as_nothing_not_success():
    out = run("pause", FakeSession("firefox.exe", PAUSED))
    assert out.startswith("pause: nothing was playing")


def test_an_unknown_verb_does_nothing():
    s = FakeSession("firefox.exe", PLAYING)
    assert "unknown command" in run("explode", s)
    assert s.calls == []


def test_a_failed_pause_is_not_counted_or_remembered():
    class Refuses(FakeSession):
        async def try_pause_async(self):
            return False
    s = Refuses("firefox.exe", PLAYING)
    assert run("pause", s).startswith("pause: nothing was playing")
    assert "firefox.exe" not in mc._paused


def test_unreadable_sessions_are_reported():
    async def boom():
        raise OSError("no winrt")
    out = asyncio.run(mc.apply("pause", boom))
    assert out.startswith("could not read media sessions")


class TestEventBusWiring:
    def test_a_media_control_monitor_reaches_apply_off_the_pump_thread(self):
        import threading
        from assistant.automation.event_bus import EventBus

        seen = {}
        done = threading.Event()

        async def fake_apply(command, sessions_provider=None):
            seen["cmd"], seen["thread"] = command, threading.current_thread().name
            done.set()
            return "ok"

        bus = EventBus()
        bus._record_fire_async = lambda mid: None
        with patch("assistant.automation.media_control.apply", fake_apply):
            bus._fire_action({"id": 1, "action_type": "media_control",
                              "action_payload": "pause firefox"}, {})
            assert done.wait(5), "apply was never called"
        assert seen["cmd"] == "pause firefox"
        assert seen["thread"] == "media-control"


def test_the_definition_prompt_offers_media_control():
    from assistant.llm.contracts import _MONITOR_PARSE_PROMPT as P
    assert "media_control" in P and "NOT code_executor" in P


def test_every_session_is_logged_so_a_filter_miss_is_diagnosable(caplog):
    import logging
    s = FakeSession("308046B0AF4A39CB", PLAYING)
    with caplog.at_level(logging.INFO, logger="event_bus.media_control"):
        run("pause firefox", s)           # filter matches nothing
    assert "308046B0AF4A39CB=4" in caplog.text


def test_an_opaque_app_id_is_matched_by_its_display_name():
    """**The live defect:** Firefox's session id is a hash, so a filter of
    "firefox" matched nothing and pause reported "nothing was playing" while
    video played."""
    ff = FakeSession("308046B0AF4A39CB", PLAYING)
    other = FakeSession("SpotifyAB.SpotifyMusic_x!Spotify", PLAYING)
    names = {"308046b0af4a39cb": "firefox", "spotifyab.spotifymusic_x!spotify": "spotify"}
    run("pause firefox", ff, other, names=names)
    assert ff.calls == ["pause"] and other.calls == []


def test_a_private_window_id_uses_its_apps_name():
    s = FakeSession("308046B0AF4A39CB;PrivateBrowsingAUMID", PLAYING)
    run("pause firefox", s, names={"308046b0af4a39cb": "firefox"})
    assert s.calls == ["pause"]


def test_without_a_name_table_the_raw_id_still_matches():
    s = FakeSession("firefox.exe", PLAYING)
    run("pause firefox", s, names={})
    assert s.calls == ["pause"]


class TestOrdering:
    def test_media_actions_run_one_at_a_time_in_event_order(self):
        """Pause then resume, fired in the same instant, must run in that order."""
        import threading
        import time
        from assistant.automation.event_bus import EventBus

        order, done = [], threading.Event()

        def slow(command):
            if command == "pause":
                time.sleep(0.3)         # the one that used to lose the race
            order.append(command)
            if len(order) == 2:
                done.set()

        bus = EventBus()
        bus._run_media_control = slow
        bus._enqueue_media_control("pause")
        bus._enqueue_media_control("resume")
        assert done.wait(5)
        assert order == ["pause", "resume"]
