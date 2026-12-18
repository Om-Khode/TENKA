"""Media transport fast path: the parser, the intent guard and the handler.

A plain "pause this video" is a Windows media-session call, not a script and not
a vision loop. These tests pin what counts as a transport command, and -- as
important -- what must NOT be claimed by it.
"""
from __future__ import annotations

import inspect
import re

import pytest

from assistant import regex_router as rr
from assistant.automation import media_control as mc


# ─── The parser: what counts as a transport command ──────────────────────────

ACCEPTED = [
    ("pause", ("pause", "")),
    ("Pause.", ("pause", "")),
    # The exact phrase that took 35 s through the vision loop on 2026-12-15.
    ("pause this video I am watching", ("pause", "")),
    ("pause the music", ("pause", "")),
    ("can you pause the music please", ("pause", "")),
    ("resume", ("play", "")),
    ("resume the music", ("play", "")),
    ("unpause", ("play", "")),
    ("play", ("play", "")),
    ("next", ("next", "")),
    ("next song", ("next", "")),
    ("skip", ("next", "")),
    ("skip this track", ("next", "")),
    ("play next", ("next", "")),
    ("previous track", ("previous", "")),
    ("prev song", ("previous", "")),
    ("play previous", ("previous", "")),
    ("stop the video", ("stop", "")),
    ("stop the music", ("stop", "")),
    # An app named in the utterance is the user's word, matched at runtime.
    ("pause this video on zzplayer", ("pause", "zzplayer")),
    ("next song on zzplayer", ("next", "zzplayer")),
    # A courtesy word must not leak into the app filter.
    ("pause this video on zzplayer please", ("pause", "zzplayer")),
    # A two-word app name is still one app.
    ("pause the music on zz player", ("pause", "zz player")),
    ("play it", ("play", "")),
    ("play this", ("play", "")),
]

# Each of these is something else, and claiming it would be the failure.
REJECTED = [
    "stop",                         # TENKA's abort / cancel
    "stop it",
    "stop that",
    "pause the meeting",
    "pause the download",
    "pause the timer",
    "play go easy",                 # has an object: a request for something
    "play some music",
    "play my music",
    "continue",                     # ordinary conversation
    "pause then play next",
    "pause and play next",
    "pause the music on zzplayer and play next",
    "pause the music on zzplayer then",          # short enough to fit the app slot
    "pause the music on zzplayer and zzother",   # two apps is a plan, not a filter
    "volume up",
    "",
    # Reviewer findings: the app slot must not swallow a trailing word or a
    # phrase that is not an app, and "play that song" asks for a song.
    "pause the music on zzplayer now",
    "pause the music on zzplayer again",
    "pause the music on zzplayer for me",
    "pause the music on zzplayer real quick",
    "pause the music in five minutes",
    "play it from the beginning",
    "play it on repeat",
    "pause it on my phone",
    "play it in the living room",
    "play that song",
    "play this track",
    "play that podcast",
]


@pytest.mark.parametrize("text,expected", ACCEPTED)
def test_a_plain_transport_phrase_is_recognised(text, expected):
    assert rr.transport_command(text) == expected


@pytest.mark.parametrize("text", REJECTED)
def test_everything_else_is_left_to_the_old_route(text):
    assert rr.transport_command(text) is None


def test_every_verb_the_parser_returns_is_one_media_control_accepts():
    verbs = {rr.transport_command(t)[0] for t, _ in ACCEPTED}
    assert verbs and verbs <= mc.TRANSPORT_VERBS


def test_no_brand_name_appears_in_the_parser():
    """THE rule. An app is named by the user at runtime, never in this pattern."""
    from assistant.core.known_apps import KNOWN_APPS
    names = {n.lower() for n in KNOWN_APPS}
    names |= {a.lower() for e in KNOWN_APPS.values() for a in e.aliases}
    names = {n for n in names if len(n) >= 4}
    assert names, "walked nothing"
    text = (rr._TRANSPORT_RE.pattern + inspect.getsource(rr.transport_command)).lower()
    hits = sorted(n for n in names if re.search(r"\b" + re.escape(n) + r"\b", text))
    assert not hits, f"brand names in the transport parser: {hits}"


# ─── pre_route: the fast path claims it, and only it ────────────────────────

def test_pre_route_claims_the_log_phrase_for_the_code_executor():
    r = rr.pre_route("pause this video I am watching")
    assert r is not None and r.intent == "code_executor"
    assert r.params["goal"] == "pause this video I am watching"


@pytest.mark.parametrize("text", ["pause the meeting", "pause then play next", "stop"])
def test_pre_route_does_not_over_claim(text):
    r = rr.pre_route(text)
    assert r is None or not (r.intent == "code_executor" and r.params.get("goal") == text)


# ─── The intent guard: a misrouted transport phrase is put back ──────────────

def _result(intent, text):
    from assistant.intent import IntentResult
    return IntentResult(intent=intent, response=text, params={"goal": text})


def _correct(intent, text):
    from assistant.intent import _post_correct_intent
    return _post_correct_intent(_result(intent, text), text)


@pytest.mark.parametrize("wrong", ["computer_task", "code_executor", "small_talk", "unknown"])
def test_the_log_phrase_is_put_back_on_the_code_executor(wrong):
    """On 2026-12-15 the classifier chose computer_task for this and the vision
    loop took 35 s to pause a video that had paused on its first click."""
    text = "pause this video I am watching"
    out = _correct(wrong, text)
    assert out.intent == "code_executor"
    assert out.params == {"goal": text.lower()}


def test_a_named_browser_does_not_send_a_transport_phrase_back_to_the_browser_tier():
    """Guard 3 turns code_executor + "on <browser>" into computer_task. For a
    transport phrase that is the wrong tier, so the transport guard runs last."""
    out = _correct("code_executor", "pause this video on firefox")
    assert out.intent == "code_executor"


def test_a_phrase_that_is_not_transport_is_left_alone():
    assert _correct("computer_task", "pause the meeting").intent == "computer_task"


@pytest.mark.parametrize("intent", ["manage_monitor", "manage_schedule", "web_search", "set_reminder"])
def test_no_other_intent_is_rewritten(intent):
    assert _correct(intent, "pause the music").intent == intent


# ─── The handler: a transport goal never reaches the model ───────────────────

import asyncio
from unittest.mock import AsyncMock, patch


def _handle(goal, *, transport, planner=None, from_planner=True):
    """Run handle_code_executor with the script generator and the media call faked.

    Patched where the handler looks them up: `code_executor.execute_code_task`
    is read off the package inside the function, and `media_control.transport`
    off its module, so both are bound on those objects.
    """
    from assistant import code_executor
    from assistant.actions import da_handlers

    task = AsyncMock(return_value="script result")
    plan = planner or AsyncMock(return_value="planned")
    with patch.object(code_executor, "execute_code_task", task), \
         patch.object(mc, "transport", transport), \
         patch.object(da_handlers, "handle_planner", plan):
        out = asyncio.run(asyncio.wait_for(
            da_handlers.handle_code_executor({"goal": goal}, "", None,
                                             _from_planner=from_planner), 10))
    return out, task, plan


def test_a_transport_goal_never_reaches_the_script_generator():
    t = AsyncMock(return_value=mc.TransportResult("paused 1 media session"))
    out, task, plan = _handle("pause this video I am watching", transport=t)
    assert out == "paused 1 media session"
    t.assert_awaited_once_with("pause", "")
    assert task.await_count == 0 and plan.await_count == 0


def test_the_named_app_reaches_transport():
    t = AsyncMock(return_value=mc.TransportResult("paused 1 media session"))
    _handle("pause this video on zzplayer", transport=t)
    t.assert_awaited_once_with("pause", "zzplayer")


def test_a_transport_goal_also_works_outside_the_planner_and_cleans_up_after_itself():
    from assistant.core.abort import abort
    abort.reset()
    t = AsyncMock(return_value=mc.TransportResult("paused 1 media session"))
    out, task, _ = _handle("pause", transport=t, from_planner=False)
    assert out == "paused 1 media session" and task.await_count == 0
    assert not abort._tasks, "the abort task registered for this call was left behind"


def test_a_goal_with_an_object_still_reaches_the_script_generator():
    t = AsyncMock(return_value=mc.TransportResult("should not be used"))
    out, task, _ = _handle("list all my playlists", transport=t)
    assert t.await_count == 0 and task.await_count == 1 and out == "script result"


def test_blind_sessions_fall_through_to_the_old_route():
    """A player that registers no media session: the fast path steps aside."""
    t = AsyncMock(return_value=mc.TransportResult("no media sessions", blind=True))
    out, task, _ = _handle("pause", transport=t)
    assert t.await_count == 1 and task.await_count == 1 and out == "script result"


def test_a_compound_request_is_not_taken_by_the_fast_path():
    t = AsyncMock(return_value=mc.TransportResult("should not be used"))
    _, task, plan = _handle("pause and play next", transport=t, from_planner=False)
    assert t.await_count == 0
    assert task.await_count + plan.await_count == 1


def test_the_capability_gate_and_intent_count_are_unchanged():
    """No new intent, no new row: the fast path lives behind code_executor's EXECUTE."""
    from assistant import config
    from assistant.core.capabilities import Capability
    from assistant.core.intent_capabilities import REQUIRED_CAPABILITY
    assert len(config.INTENTS) == 41
    assert "media_control" not in config.INTENTS
    assert REQUIRED_CAPABILITY["code_executor"] is Capability.EXECUTE


def test_an_exception_from_transport_falls_through_instead_of_breaking_the_turn():
    t = AsyncMock(side_effect=OSError("com error"))
    out, task, _ = _handle("pause", transport=t)
    assert t.await_count == 1 and task.await_count == 1 and out == "script result"


# ─── The bare app form: "pause <app>", resolved through KNOWN_APPS at runtime ─

BARE_ACCEPTED = [
    ("pause spotify", ("pause", "spotify")),
    ("resume spotify", ("play", "spotify")),
    ("unpause spotify", ("play", "spotify")),
    ("pause the spotify app", ("pause", "spotify")),
    ("pause spotify media", ("pause", "spotify")),
    ("pause youtube music", ("pause", "youtube music")),
    ("pause firefox", ("pause", "firefox")),
    ("can you pause firefox please", ("pause", "firefox")),
]

BARE_REJECTED = [
    "pause zzplayer",        # not a known app: the old route decides
    "pause download",
    "pause timer",
    "pause recording",
    "play spotify",          # ambiguous: open it? resume it? play something?
    "stop spotify",          # could mean quit
    "next spotify",
    "pause spotify and play next",
]


@pytest.mark.parametrize("text,expected", BARE_ACCEPTED)
def test_a_known_app_named_without_a_preposition_is_recognised(text, expected):
    assert rr.transport_command(text) == expected


@pytest.mark.parametrize("text", BARE_REJECTED)
def test_an_unknown_word_or_an_ambiguous_verb_is_left_to_the_old_route(text):
    assert rr.transport_command(text) is None


def test_a_new_known_apps_row_is_all_it_takes_for_a_new_app():
    """THE rule: behaviour is data. Nothing in the parser names an app."""
    from unittest.mock import patch
    from assistant.core.known_apps import KNOWN_APPS, AppEntry
    assert rr.transport_command("pause zzplayer") is None
    with patch.dict(KNOWN_APPS, {"zzplayer": AppEntry("music_app", [])}):
        assert rr.transport_command("pause zzplayer") == ("pause", "zzplayer")
    assert rr.transport_command("pause zzplayer") is None


def test_pre_route_and_the_guard_follow_the_bare_form():
    r = rr.pre_route("pause spotify")
    assert r is not None and r.intent == "code_executor"
    assert _correct("computer_task", "pause spotify").intent == "code_executor"
    assert _correct("computer_task", "pause timer").intent == "computer_task"


# ─── "make sure it is paused": a state asked for, safe to ask twice ──────────

ENSURE_ACCEPTED = [
    ("make sure this video is paused", "pause"),
    ("make sure the video is paused", "pause"),
    ("make sure it's paused", "pause"),
    ("make sure it is paused", "pause"),
    ("can you make sure the music is paused please", "pause"),
    ("ensure the song is paused", "pause"),
    ("make sure this video is playing", "play"),
]

ENSURE_REJECTED = [
    "make sure the download is paused",
    "make sure the video is uploaded",
    "make sure the video is paused and close the tab",
    "is this video paused",
    "make sure the door is closed",
    "make sure the video is not paused",
]


@pytest.mark.parametrize("text,verb", ENSURE_ACCEPTED)
def test_asking_for_a_media_state_is_a_transport_command(text, verb):
    assert rr.transport_command(text) == (verb, "")


@pytest.mark.parametrize("text", ENSURE_REJECTED)
def test_other_make_sure_requests_stay_with_the_old_route(text):
    assert rr.transport_command(text) is None


def test_the_logged_phrase_no_longer_reaches_the_vision_loop():
    assert _correct("computer_task", "make sure this video is paused").intent == "code_executor"
