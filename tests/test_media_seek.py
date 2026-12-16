"""test_media_seek.py — "rewind 5 seconds" moves the player through Windows.

All-stub: the media sessions are fakes and nothing is played or moved.

Run: py -3.11 -m pytest tests/test_media_seek.py -q
"""

from __future__ import annotations

import asyncio
import datetime as dt
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from assistant.automation import media_control as mc
from assistant.intent import IntentResult, _post_correct_intent
from assistant.regex_router import pre_route, seek_command

NOW = dt.datetime(2026, 1, 1, 12, 0, 0, tzinfo=dt.timezone.utc)
PLAYING, PAUSED = 4, 5


def secs(n):
    return dt.timedelta(seconds=n)


class Player:
    def __init__(self, position=100.0, status=PAUSED, end=600.0, age=0.0,
                 seekable=True, accepts=True, rate=1.0):
        self.source_app_user_model_id = "zz"
        self.status, self.accepts, self.moved = status, accepts, []
        self.info = SimpleNamespace(
            playback_status=status, playback_rate=rate,
            controls=SimpleNamespace(is_playback_position_enabled=seekable))
        self.timeline = SimpleNamespace(
            position=secs(position), end_time=secs(end), max_seek_time=secs(end),
            min_seek_time=secs(0), last_updated_time=NOW - secs(age))

    title = "a film"

    async def try_get_media_properties_async(self):
        return SimpleNamespace(title=self.title)

    def blank(self, age=0.0):
        """What a browser reports for a while after being moved."""
        self.timeline = SimpleNamespace(
            position=secs(0), end_time=secs(0), max_seek_time=secs(0),
            min_seek_time=secs(0), last_updated_time=NOW - secs(age))

    def get_playback_info(self):
        return self.info

    def get_timeline_properties(self):
        return self.timeline

    async def try_change_playback_position_async(self, ticks):
        self.moved.append(ticks / 10_000_000)
        return self.accepts


@pytest.fixture(autouse=True)
def forget():
    mc._last_seek.clear()
    yield
    mc._last_seek.clear()


def seek(amount, *players, after=0):
    async def sessions():
        return list(players)

    async def current():
        return players[0] if players else None

    return asyncio.run(asyncio.wait_for(
        mc.seek(amount, sessions_provider=sessions, current_provider=current,
        now=NOW + secs(after)), 20))


# ─── Moving ──────────────────────────────────────────────────────────────────


def test_back_and_forward_from_where_it_is():
    p = Player()
    assert seek(-5, p).reply == "Rewound 5 seconds." and p.moved == [95.0]
    p = Player()
    assert seek(30, p).reply == "Skipped ahead 30 seconds." and p.moved == [130.0]


def test_a_playing_video_has_moved_on_since_it_last_said_where_it_was():
    p = Player(position=10, status=PLAYING, age=40, rate=2.0)
    seek(-5, p)
    assert p.moved == [85.0]


def test_a_paused_one_has_not():
    p = Player(position=10, status=PAUSED, age=40)
    seek(-5, p)
    assert p.moved == [5.0]


def test_it_stays_inside_the_video():
    a, b = Player(position=3), Player(position=595)
    seek(-30, a), seek(30, b)
    assert a.moved == [0.0] and b.moved == [600.0]


@pytest.mark.parametrize("player", [
    Player(end=0),                                  # no length, a live stream
    Player(status=PLAYING, age=10 ** 9),            # it never said when
])
def test_an_unknown_position_is_not_guessed_at(player):
    result = seek(-5, player)
    assert player.moved == [] and "didn't move it" in result.reply and not result.blind


def test_a_player_that_cannot_seek_says_so():
    p = Player(seekable=False)
    assert seek(-5, p).reply == "That player can't skip around." and p.moved == []


def test_a_refused_move_is_not_reported_as_done():
    assert seek(-5, Player(accepts=False)).reply == "That player wouldn't move."


def test_no_sessions_leaves_it_to_the_old_route():
    assert seek(-5).blind


# ─── Saying it ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("said,amount", [
    ("rewind this video 5sec", -5), ("rewind 5 seconds", -5), ("rewind", -10),
    ("rewind the video", -10), ("rewind 15", -15), ("go back 10 seconds", -10),
    ("can you skip back 2 minutes", -120), ("fast forward", 10),
    ("fast-forward 20 secs", 20), ("skip ahead 30 seconds please", 30),
    ("skip 30 seconds", 30), ("forward by 5 seconds in this video", 5),
])
def test_asked_for(said, amount):
    assert seek_command(said) == amount


@pytest.mark.parametrize("said", [
    "go back", "go back 2", "go back 2 pages", "skip", "skip this song", "forward",
    "forward this email", "go back to the previous page", "rewind 5 seconds and pause",
    "rewind the tape in my memory", "skip ahead 30",
])
def test_not_asked_for(said):
    assert seek_command(said) is None


def test_the_fast_path_and_the_classifier_correction_both_catch_it():
    assert pre_route("rewind this video 5sec").intent == "code_executor"
    wrong = IntentResult(intent="computer_task", response="", params={})
    assert _post_correct_intent(wrong, "rewind this video 5sec").intent == "code_executor"


def test_the_handler_seeks_without_writing_a_script():
    from assistant.actions import da_handlers
    asked = []

    async def fake(amount):
        asked.append(amount)
        return mc.TransportResult("Rewound 5 seconds.")

    with patch.object(mc, "seek", fake):
        reply = asyncio.run(asyncio.wait_for(da_handlers.handle_code_executor(
            {"goal": "rewind this video 5sec"}, "", _from_planner=True), 20))
    assert reply == "Rewound 5 seconds." and asked == [-5]


# ─── After it has been moved ─────────────────────────────────────────────────
# Seen live: every "I can't tell where that is up to" came within a minute of a
# seek that had worked.


def test_a_second_move_works_from_where_the_first_one_went():
    p = Player(position=100, status=PLAYING)
    seek(-5, p)                      # to 95
    p.blank(age=0)
    assert seek(-5, p, after=20).reply == "Rewound 5 seconds."
    assert p.moved == [95.0, 110.0]  # 95 + 20 played - 5


def test_time_spent_paused_is_not_counted():
    p = Player(position=100, status=PAUSED)
    seek(-5, p)
    p.blank(age=0)
    seek(-5, p, after=40)
    assert p.moved == [95.0, 90.0]


def test_a_different_video_is_not_moved_from_the_old_one():
    p = Player(position=100)
    seek(-5, p)
    p.blank()
    p.title = "another film"
    assert "didn't move it" in seek(-5, p, after=5).reply and p.moved == [95.0]


def test_an_old_move_is_forgotten():
    p = Player(position=100)
    seek(-5, p)
    p.blank()
    assert "didn't move it" in seek(-5, p, after=mc._REMEMBER_SECS + 1).reply


def test_a_fresh_report_beats_what_was_remembered():
    p = Player(position=100)
    seek(-5, p)
    p.timeline.position = secs(300)
    seek(-5, p, after=5)
    assert p.moved == [95.0, 295.0]


# Seen live: "skip ahead 30 mins" on a three minute song said it had skipped
# 1800 seconds.


def test_a_move_past_the_end_says_it_went_to_the_end():
    assert seek(1800, Player(position=100)).reply == "Skipped to the end."


def test_a_move_past_the_start_says_it_went_to_the_start():
    assert seek(-60, Player(position=3)).reply == "Rewound to the start."


def test_a_move_that_lands_exactly_on_the_end_keeps_the_amount():
    assert seek(30, Player(position=570)).reply == "Skipped ahead 30 seconds."
