"""The watcher samples the quiet gate after each boundary, records it, says nothing."""
import pytest

from assistant import boundary_watch, config, proactive
from assistant.core import boundary_log
from assistant.core.boundary import MediaEndDetector, ReturnDetector


class World:
    def __init__(self, tmp_path):
        self.now = 1000.0
        self.idle = 0.0
        self.key = 0.0
        self.closed = ["typing"]
        self.path = tmp_path / "b.jsonl"
        self.watch = boundary_watch.BoundaryWatch(
            path=self.path, idle_fn=lambda: self.idle, gate_fn=lambda: self.closed,
            key_fn=lambda: self.key, snapshot_fn=lambda: True, clock=lambda: self.now,
            media=MediaEndDetector(), returned=ReturnDetector())

    def at(self, now, idle=0.0):
        self.now, self.idle, self.key = now, idle, idle
        self.watch.tick()

    def focus(self, app):
        self.watch.on_bus_event({"event_type": "window_focus", "source_app": app})

    def play(self, status, pos, dur=600.0):
        self.watch.on_bus_event({"event_type": "media_playback", "source_app": "player",
                                 "status": status, "position_secs": pos,
                                 "duration_secs": dur})

    def records(self):
        return boundary_log.read(self.path)

    def leave_and_return(self, back_to="editor"):
        self.at(1000)
        for t in range(1100, 2500, 100):
            self.at(t, idle=t - 1000)
        if back_to:
            self.focus(back_to)
        self.at(2505, idle=1)


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


def test_gate_is_sampled_from_the_moment_of_the_ending(w):
    w.play("playing", 1)
    w.play("paused", 600)                      # ends at t=1000
    for t in (1020, 1025, 1030, 1060):
        w.at(t)
    assert w.records() == []                   # still sampling
    w.closed = []
    w.at(1120)
    [r] = w.records()
    assert r["kind"] == "media_ended" and r["at"] == 1000.0
    assert r["samples"] == [
        {"after": 20, "closed": ["typing"]}, {"after": 30, "closed": ["typing"]},
        {"after": 60, "closed": ["typing"]}, {"after": 120, "closed": []}]
    assert "same_app" not in r
    w.at(1500)
    assert len(w.records()) == 1


@pytest.mark.parametrize("back_to, same", [("editor", True), ("browser", False)])
def test_same_app_is_judged_a_minute_after_return(w, back_to, same):
    w.focus("editor")
    w.leave_and_return()
    w.focus(back_to)
    for t in (2570, 2630):
        w.at(t)
    assert w.records()[0]["same_app"] is same


def test_same_app_is_unknown_without_any_focus_event(w):
    w.leave_and_return(back_to=None)
    for t in (2570, 2630):
        w.at(t)
    assert w.records()[0]["same_app"] is None


@pytest.mark.parametrize("status, playing", [("playing", True), ("paused", False)])
def test_return_record_carries_whether_media_was_playing(w, status, playing):
    w.play(status, 5)
    w.leave_and_return()
    w.watch.stop()
    [r] = [r for r in w.records() if r["kind"] == "returned"]
    assert r["media_playing"] is playing


def test_stop_writes_what_is_half_sampled(w):
    w.leave_and_return()
    w.watch.stop()
    assert len(w.records()) == 1


def test_a_failing_gate_is_recorded_as_unknown(w):
    def boom():
        raise RuntimeError
    w.watch._gate = boom
    w.leave_and_return()
    w.watch.stop()
    assert w.records()[0]["samples"][0]["closed"] == ["gate_unknown"]


def test_nothing_is_ever_queued_to_be_spoken(w):
    before = proactive.get_queue().qsize()
    w.leave_and_return()
    w.at(2700)
    assert w.records() and proactive.get_queue().qsize() == before


class Bus:
    def __init__(self):
        self.listeners = []

    def add_event_listener(self, fn):
        self.listeners.append(fn)

    def remove_event_listener(self, fn):
        self.listeners.remove(fn)


def _deps():
    return dict(idle_fn=lambda: 0.0, gate_fn=lambda: [], key_fn=lambda: 0.0,
                snapshot_fn=lambda: False)


def test_switch_off_subscribes_nothing(monkeypatch):
    monkeypatch.setattr(config, "BOUNDARY_LOG_ENABLED", False)
    bus = Bus()
    assert boundary_watch.start_if_enabled(bus, **_deps()) is None
    assert bus.listeners == []


def test_switch_on_subscribes_and_stop_unsubscribes(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "BOUNDARY_LOG_ENABLED", True)
    monkeypatch.setattr(config, "SANDBOX_DIR", tmp_path)
    bus = Bus()
    watch = boundary_watch.start_if_enabled(bus, **_deps())
    assert watch is not None and len(bus.listeners) == 1
    watch.stop()
    assert bus.listeners == []


def test_switch_defaults_off():
    from assistant.core import runtime_config
    assert runtime_config.REGISTRY["boundary_log_enabled"]["default"] is False
