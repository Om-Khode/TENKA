"""`media_playback` is a second stream that must not disturb `media_changed`."""
import ctypes
from datetime import timedelta
from types import SimpleNamespace

import pytest

from assistant.automation.event_bus import check_dispatch
from assistant.automation.event_sources import media


@pytest.fixture(autouse=True)
def no_post(monkeypatch):
    # The source wakes the pump thread; there is none here.
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(
        user32=SimpleNamespace(PostThreadMessageW=lambda *a: 1)), raising=False)


class Session:
    source_app_user_model_id = "player"

    def __init__(self):
        self.status, self.position, self.duration = 4, 10.0, 600.0
        self.handlers: dict[str, dict] = {"media": {}, "info": {}, "time": {}}
        self._token = 0
        self.broken_timeline = False

    def _add(self, kind, fn):
        self._token += 1
        self.handlers[kind][self._token] = fn
        return self._token

    def add_media_properties_changed(self, fn): return self._add("media", fn)
    def add_playback_info_changed(self, fn): return self._add("info", fn)
    def add_timeline_properties_changed(self, fn): return self._add("time", fn)
    def remove_media_properties_changed(self, t): del self.handlers["media"][t]
    def remove_playback_info_changed(self, t): del self.handlers["info"][t]
    def remove_timeline_properties_changed(self, t): del self.handlers["time"][t]

    def get_playback_info(self):
        return SimpleNamespace(playback_status=self.status)

    def get_timeline_properties(self):
        if self.broken_timeline:
            raise OSError("gone")
        return SimpleNamespace(position=timedelta(seconds=self.position),
                               end_time=timedelta(seconds=self.duration))

    async def try_get_media_properties_async(self):
        return SimpleNamespace(title="Secret Song", artist="Someone", album_title="")

    def fire(self, kind):
        for fn in list(self.handlers[kind].values()):
            fn(self, None)


def source(session):
    got = []
    src = media.MediaEventSource(got.append, thread_id=0)
    src._manager = SimpleNamespace(get_current_session=lambda: session)
    src._attach_current_session()
    return src, got


def of(got, event_type):
    return [e for e in got if e["event_type"] == event_type]


def test_playback_report_does_not_displace_a_pending_track_change():
    s = Session()
    src, got = source(s)
    s.fire("media")
    s.position = 20.0
    s.fire("time")
    src.handle_queued_event()
    assert len(of(got, "media_changed")) == 1
    assert of(got, "media_playback")


def test_every_distinct_report_arrives_in_order():
    s = Session()
    src, got = source(s)                      # initial state on attach
    for s.position in (20.0, 30.0):
        s.fire("time")
    s.status = 5
    s.fire("info")
    src.handle_queued_event()
    assert [(e["status"], e["position_secs"]) for e in of(got, "media_playback")] == [
        ("playing", 10.0), ("playing", 20.0), ("playing", 30.0), ("paused", 30.0)]


def test_identical_repeats_are_queued_once():
    s = Session()
    src, got = source(s)
    for _ in range(20):
        s.fire("info")
        s.fire("time")
    src.handle_queued_event()
    assert len(of(got, "media_playback")) == 1


def test_reattaching_does_not_stack_playback_handlers():
    s = Session()
    src, _ = source(s)
    src._attach_current_session()
    src._attach_current_session()
    assert {k: len(s.handlers[k]) for k in ("info", "time")} == {"info": 1, "time": 1}


def test_a_session_that_stops_being_current_still_reports_track_changes():
    old, new = Session(), Session()
    src, got = source(old)
    src._manager = SimpleNamespace(get_current_session=lambda: new)
    src._attach_current_session()
    old.fire("media")
    src.handle_queued_event()
    assert len(of(got, "media_changed")) == 1


def test_only_the_report_made_on_attaching_is_marked_initial():
    s = Session()
    src, got = source(s)
    s.position = 20.0
    s.fire("time")
    src._attach_current_session()          # same state: still reported
    src.handle_queued_event()
    assert [e["initial"] for e in of(got, "media_playback")] == [True, False, True]


def test_losing_every_session_is_reported_as_nothing_playing():
    s = Session()
    src, got = source(s)
    src._manager = SimpleNamespace(get_current_session=lambda: None)
    src._attach_current_session()
    src.handle_queued_event()
    last = of(got, "media_playback")[-1]
    assert (last["status"], last["initial"]) == ("closed", True)


def test_playback_is_not_offered_as_a_monitor_type():
    assert media.MediaEventSource.event_types == frozenset({"media_changed"})


def test_payload_holds_no_content():
    s = Session()
    src, got = source(s)
    src.handle_queued_event()
    assert set(got[0]) == {"event_type", "source_app", "status", "position_secs",
                           "duration_secs", "initial", "timestamp"}


def test_broken_timeline_emits_nothing_and_leaves_track_changes_working():
    s = Session()
    s.broken_timeline = True
    src, got = source(s)
    s.fire("media")
    src.handle_queued_event()
    assert not of(got, "media_playback") and len(of(got, "media_changed")) == 1


def test_track_change_monitor_does_not_match_playback_events():
    monitor = {"event_type": "media_changed"}
    assert not check_dispatch(monitor, {"event_type": "media_playback"}, now=0.0)
