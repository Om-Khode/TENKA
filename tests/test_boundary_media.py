"""`media_ended`: only a playback that reached its end and was followed by silence."""
from assistant.core.boundary import Boundary, MediaEndDetector


def ev(status, pos=None, dur=None, app="player"):
    return {"source_app": app, "status": status,
            "position_secs": pos, "duration_secs": dur}


def feed(detector, *reports):
    for now, report in reports:
        detector.on_playback(report, now=now)


def ended(status="paused", dur=600.0):
    d = MediaEndDetector()
    feed(d, (0, ev("playing", 10, dur)), (590, ev(status, dur, dur)))
    return d


def test_natural_end_emits_once_after_the_settle_window():
    d = ended()
    assert d.tick(now=609.9) is None
    assert d.tick(now=610) == Boundary(
        "media_ended", 590, {"source_app": "player", "duration_secs": 600.0})
    assert d.tick(now=700) is None


def test_stopped_or_closed_at_the_end_counts():
    for status in ("stopped", "closed"):
        assert ended(status).tick(now=700) is not None


def test_pause_mid_track_is_not_an_end():
    d = MediaEndDetector()
    feed(d, (0, ev("playing", 0, 600)), (100, ev("paused", 100, 600)))
    assert d.tick(now=1000) is None


def test_state_found_on_attaching_to_a_session_is_never_an_end():
    # One browser tab closed mid-track; another, long finished, becomes current.
    d = MediaEndDetector()
    feed(d, (0, ev("playing", 100, 900)),
         (5, {**ev("paused", 600, 600), "initial": True}))
    assert d.tick(now=100) is None
    feed(d, (6, ev("paused", 600, 600)))           # nor its repeats
    assert d.tick(now=100) is None


def test_attaching_to_a_stopped_session_keeps_a_real_end_waiting():
    d = ended()
    feed(d, (595, {**ev("paused", 3, 600, app="other"), "initial": True}))
    assert d.tick(now=700) is not None


def test_session_that_stops_reporting_is_not_an_end():
    d = MediaEndDetector()
    feed(d, (0, ev("playing", 590, 600)))
    assert d.tick(now=10_000) is None


def test_already_ended_item_seen_first_is_not_an_end():
    d = MediaEndDetector()
    feed(d, (0, ev("paused", 600, 600)))
    assert d.tick(now=100) is None


def test_blank_playing_report_after_the_end_cancels_it():
    d = ended()
    feed(d, (595, ev("playing", 0, 0)))
    assert d.tick(now=700) is None


def test_another_app_starting_cancels_it():
    d = ended()
    feed(d, (595, ev("playing", 1, 200, app="other")))
    assert d.tick(now=700) is None


def test_blank_playing_report_before_the_end_does_not_hide_it():
    d = MediaEndDetector()
    feed(d, (0, ev("playing", 10, 600)), (300, ev("playing", 0, 0)),
         (590, ev("paused", 600, 600)))
    assert d.tick(now=700) is not None


def test_item_under_a_minute_is_ignored():
    assert ended(dur=59.0).tick(now=700) is None


def test_duration_jitter_while_playing_is_not_an_end():
    d = MediaEndDetector()
    feed(d, (0, ev("playing", 99, 128.6)), (2, ev("playing", 122, 123.6)))
    assert d.tick(now=100) is None


def test_unknown_position_or_duration_is_not_an_end():
    for pos, dur in ((None, 600), (600, None), (0, 0)):
        d = MediaEndDetector()
        feed(d, (0, ev("playing", 1, 600)), (5, ev("paused", pos, dur)))
        assert d.tick(now=100) is None


def test_repeated_ending_reports_do_not_restart_the_wait_or_emit_twice():
    d = ended()
    feed(d, (605, ev("paused", 600, 600)))
    assert d.tick(now=610) is not None
    feed(d, (611, ev("paused", 600, 600)))
    assert d.tick(now=700) is None
