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
