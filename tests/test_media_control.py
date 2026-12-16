"""media_control: pause/resume through media sessions, no model and no window."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from assistant.automation import media_control as mc

PLAYING, PAUSED = 4, 5


_CONTROLS = ("is_play_enabled", "is_pause_enabled", "is_stop_enabled", "is_next_enabled",
             "is_previous_enabled", "is_play_pause_toggle_enabled")


class FakeSession:
    """`disabled=("is_next_enabled",)` makes the player decline that operation."""

    def __init__(self, app_id, status, disabled=()):
        self.source_app_user_model_id = app_id
        self.status = status
        self.calls = []
        self.controls = SimpleNamespace(**{c: c not in disabled for c in _CONTROLS})

    def get_playback_info(self):
        return SimpleNamespace(playback_status=self.status, controls=self.controls)

    async def try_pause_async(self):
        self.calls.append("pause")
        self.status = PAUSED
        return True

    async def try_play_async(self):
        self.calls.append("play")
        self.status = PLAYING
        return True

    async def try_stop_async(self):
        self.calls.append("stop")
        self.status = PAUSED
        return True

    async def try_skip_next_async(self):
        self.calls.append("next")
        return True

    async def try_skip_previous_async(self):
        self.calls.append("previous")
        return True

    async def try_toggle_play_pause_async(self):
        self.calls.append("toggle")
        self.status = PAUSED if self.status == PLAYING else PLAYING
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


# ─── transport(): what a person says, as opposed to what a monitor installs ───

def go(verb, *sessions, app="", current=None, names=None):
    async def _names():
        return names or {}

    async def _current():
        return current
    return asyncio.run(asyncio.wait_for(
        mc.transport(verb, app, sessions_provider=_provider(*sessions),
                     names_provider=_names, current_provider=_current), 5))


def test_the_transport_verbs_are_the_ones_the_parser_will_use():
    assert mc.TRANSPORT_VERBS == {"pause", "play", "toggle", "stop", "next", "previous"}
    assert mc.VERBS == {"pause", "resume"}, "the monitor contract must not change"


def test_play_restarts_a_session_the_user_paused_by_hand():
    """`_paused` is empty: nobody here paused it. Monitor `resume` would refuse."""
    s = FakeSession("firefox.exe", PAUSED)
    out = go("play", s, current=s)
    assert s.calls == ["play"] and not mc._paused
    assert not out.reply.startswith("play: ") and not out.blind


def test_play_does_not_touch_the_set_resume_depends_on():
    """The session `play` acts on is the one in `_paused`, so a `play` that
    discarded it from the set would show here."""
    ours, other = FakeSession("a.exe", PLAYING), FakeSession("b.exe", PAUSED)
    run("pause", ours)
    before = set(mc._paused)
    assert "a.exe" in before
    go("play", ours, other, current=ours)
    assert mc._paused == before


def test_pause_with_an_app_leaves_another_playing_app_alone():
    ff, sp = FakeSession("firefox.exe", PLAYING), FakeSession("spotify.exe", PLAYING)
    go("pause", ff, sp, app="firefox")
    assert ff.calls == ["pause"] and sp.calls == []


def test_pause_without_an_app_pauses_everything_playing():
    ff, sp, idle = (FakeSession("firefox.exe", PLAYING), FakeSession("spotify.exe", PLAYING),
                    FakeSession("other.exe", PAUSED))
    go("pause", ff, sp, idle)
    assert ff.calls == ["pause"] and sp.calls == ["pause"] and idle.calls == []


@pytest.mark.parametrize("verb", ["play", "next", "previous", "stop", "toggle"])
def test_a_single_target_verb_calls_exactly_one_session_the_current_one(verb):
    a, b = FakeSession("a.exe", PAUSED), FakeSession("b.exe", PLAYING if verb != "play" else PAUSED)
    go(verb, a, b, current=b)
    assert a.calls == [] and len(b.calls) == 1


@pytest.mark.parametrize("verb", ["play", "next", "previous", "stop", "toggle"])
def test_a_named_app_picks_the_matching_session_not_the_current_one(verb):
    ff, sp = FakeSession("firefox.exe", PLAYING if verb != "play" else PAUSED), FakeSession("spotify.exe", PLAYING)
    go(verb, ff, sp, app="firefox", current=sp)
    assert sp.calls == [] and len(ff.calls) == 1


def test_a_named_app_prefers_the_matching_session_that_is_playing():
    idle, live = FakeSession("firefox.exe", PAUSED), FakeSession("firefox-2.exe", PLAYING)
    go("next", idle, live, app="firefox", current=None)
    assert idle.calls == [] and live.calls == ["next"]


@pytest.mark.parametrize("verb,disabled", [("next", "is_next_enabled"),
                                           ("previous", "is_previous_enabled"),
                                           ("play", "is_play_enabled")])
def test_an_operation_the_player_does_not_offer_is_reported_not_called(verb, disabled):
    s = FakeSession("a.exe", PAUSED if verb == "play" else PLAYING, disabled=(disabled,))
    out = go(verb, s, current=s)
    assert s.calls == [], "called an operation the player said it cannot do"
    assert "can't" in out.reply and not out.blind


def test_stop_falls_back_to_pause_when_the_player_cannot_stop_and_says_so():
    s = FakeSession("a.exe", PLAYING, disabled=("is_stop_enabled",))
    out = go("stop", s, current=s)
    assert s.calls == ["pause"] and out.reply.startswith("Paused")


def test_stop_calls_stop_when_the_player_offers_it():
    s = FakeSession("a.exe", PLAYING)
    go("stop", s, current=s)
    assert s.calls == ["stop"]


def test_a_player_that_refuses_is_not_reported_as_success():
    class Refuses(FakeSession):
        async def try_skip_next_async(self):
            return False
    s = Refuses("a.exe", PLAYING)
    assert "wouldn't" in go("next", s, current=s).reply


def test_play_on_something_already_playing_says_so_without_calling():
    s = FakeSession("a.exe", PLAYING)
    out = go("play", s, current=s)
    assert s.calls == [] and "already" in out.reply


def test_a_named_app_with_no_matching_session_is_an_honest_result_not_blind():
    s = FakeSession("firefox.exe", PLAYING)
    out = go("play", s, app="nonexistent", current=s)
    assert s.calls == [] and not out.blind and "nonexistent" in out.reply
    assert "browser" in out.reply, "a browser player has no name of its own; say what works"


def test_zero_sessions_is_blind_and_names_the_fallback_in_the_log(caplog):
    import logging
    with caplog.at_level(logging.INFO, logger="event_bus.media_control"):
        out = go("pause")
    assert out.blind
    assert "falling back" in caplog.text


def test_sessions_that_are_all_idle_are_not_blind():
    out = go("pause", FakeSession("a.exe", PAUSED))
    assert not out.blind and out.reply.startswith("Nothing was playing")


def test_unreadable_sessions_are_reported_by_transport_too():
    async def boom():
        raise OSError("no winrt")
    out = asyncio.run(mc.transport("pause", "", sessions_provider=boom))
    assert out.reply.startswith("could not read media sessions") and out.blind


def test_an_unknown_transport_verb_does_nothing():
    s = FakeSession("a.exe", PLAYING)
    out = go("explode", s, current=s)
    assert s.calls == [] and "unknown" in out.reply


def test_a_player_that_refuses_pause_is_not_reported_as_nothing_playing():
    class Refuses(FakeSession):
        async def try_pause_async(self):
            return False
    out = go("pause", Refuses("a.exe", PLAYING))
    assert "wouldn't" in out.reply and "Nothing was playing" not in out.reply


def test_pause_counts_only_the_sessions_that_paused():
    class Refuses(FakeSession):
        async def try_pause_async(self):
            return False
    ok = FakeSession("b.exe", PLAYING)
    assert go("pause", Refuses("a.exe", PLAYING), ok).reply == "Paused."


def test_a_failure_reading_the_current_session_is_blind_not_an_exception():
    async def boom():
        raise OSError("com error")
    s = FakeSession("a.exe", PLAYING)
    out = asyncio.run(mc.transport("next", "", sessions_provider=_provider(s),
                                   current_provider=boom))
    assert out.blind and s.calls == []


def test_replies_are_plain_sentences_not_log_lines():
    ff, sp = FakeSession("a.exe", PLAYING), FakeSession("b.exe", PLAYING)
    assert go("pause", ff).reply == "Paused."
    assert go("pause", FakeSession("a.exe", PLAYING), FakeSession("b.exe", PLAYING)).reply == "Paused 2 players."
    for verb, want in (("next", "Skipped to the next track."), ("stop", "Stopped."),
                       ("toggle", "Toggled.")):
        s = FakeSession("a.exe", PLAYING)
        assert go(verb, s, current=s).reply == want
    p = FakeSession("a.exe", PAUSED)
    assert go("play", p, current=p).reply == "Playing."
    assert go("pause", FakeSession("a.exe", PAUSED), app="a.exe").reply.startswith("Nothing was playing")


# ─── previous: go back a track by observation, not by assuming a threshold ───

class Tracks(FakeSession):
    """A player whose first 'previous' restarts the song (`restarts`), and whose
    title shows up `lag` reads late. `readable=False` hides the title."""

    def __init__(self, queue, restarts=True, lag=0, readable=True):
        super().__init__("a.exe", PLAYING)
        self.queue, self.i, self.restarts, self.lag, self.readable = queue, len(queue) - 1, restarts, lag, readable
        self.shown, self.pending, self.wait, self._restarted = queue[-1], None, 0, False

    async def try_skip_previous_async(self):
        self.calls.append("previous")
        if self.restarts and not self._restarted:
            self._restarted = True                  # position reset, same title
            return True
        self._restarted = False
        self.i = max(0, self.i - 1)
        self.pending, self.wait = self.queue[self.i], self.lag
        return True

    async def try_get_media_properties_async(self):
        if not self.readable:
            raise OSError("no properties")
        if self.pending is not None:
            if self.wait > 0:
                self.wait -= 1
            else:
                self.shown, self.pending = self.pending, None
        return SimpleNamespace(title=self.shown)


@pytest.fixture()
def _no_settle(monkeypatch):
    monkeypatch.setattr(mc, "_SETTLE_SECS", 0)


def test_previous_goes_back_one_call_when_the_title_changes(_no_settle):
    s = Tracks(["t1", "t2", "t3"], restarts=False)
    out = go("previous", s, current=s)
    assert s.calls == ["previous"] and out.reply == "Went back to the previous track."


def test_previous_calls_again_when_the_first_call_only_restarted_the_track(_no_settle):
    s = Tracks(["t1", "t2", "t3"], restarts=True)
    out = go("previous", s, current=s)
    assert s.calls == ["previous", "previous"] and out.reply == "Went back to the previous track."


def test_previous_never_calls_more_than_twice_and_says_when_it_only_restarted(_no_settle):
    s = Tracks(["only"], restarts=True)
    out = go("previous", s, current=s)
    assert s.calls == ["previous", "previous"] and out.reply == "Restarted the current track."


def test_a_title_that_arrives_late_does_not_trigger_a_second_call(_no_settle):
    """Over-skipping is the failure to avoid: a slow title is not a restart."""
    s = Tracks(["t1", "t2", "t3"], restarts=False, lag=2)
    go("previous", s, current=s)
    assert s.calls == ["previous"]


def test_previous_with_an_unreadable_title_is_a_single_call(_no_settle):
    s = Tracks(["t1", "t2"], restarts=True, readable=False)
    out = go("previous", s, current=s)
    assert s.calls == ["previous"] and out.reply == "Went back to the previous track."


def test_next_is_never_observed_or_repeated(_no_settle):
    s = FakeSession("a.exe", PLAYING)
    go("next", s, current=s)
    assert s.calls == ["next"]


def test_pause_of_an_app_with_no_session_says_so_rather_than_nothing_playing():
    """A browser session has no name of its own: "nothing was playing in <site>"
    is a claim about a player this module never found."""
    s = FakeSession("a.exe", PLAYING)
    out = go("pause", s, app="zzsite", current=s)
    assert out.reply.startswith("I can't find a zzsite player.")
    assert s.calls == [] and not out.blind
