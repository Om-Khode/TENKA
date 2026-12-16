"""test_vision_done_claim.py — KI-75 and KI-76.

KI-75: the planner prompt asks for `done: true`, and the loop never read it. A
plan that said so with no actions also could not tick a TODO, so the loop ran to
its step limit and reported a failure for work that had succeeded.

KI-76: the media verifier imported a package that is not installed. Making it
work turns on a verdict path that had never run, so what that path may decide is
pinned here too.

All-stub. The screen, the model and the action executor are replaced; nothing
reaches the mouse, the keyboard or a real media session.

Run: py -3.11 -m pytest tests/test_vision_done_claim.py -q
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

import assistant.config as config
import assistant.io.screen as screen_mod
import assistant.llm as llm_mod
import assistant.llm.contracts as contracts_mod
import assistant.telemetry as telemetry
from assistant.automation.vision import agent, verifier

CLAIM = {"thinking": "it is already paused", "actions": [], "done": True, "summary": "Paused."}
ACT = {"thinking": "click it", "actions": [{"type": "wait", "seconds": 0}], "done": False}


# ─── The loop and a `done: true` plan ────────────────────────────────────────


def drive(monkeypatch, plans, verdicts):
    """Run the loop over scripted plans and verifier verdicts. The last of each
    repeats. Returns (reply, planner prompts, verifier calls)."""
    prompts, verifies = [], []

    async def fake_plan(*, image_base64, prompt, system_prompt, json_mode):
        prompts.append(prompt)
        return SimpleNamespace(text=json.dumps(plans[min(len(prompts), len(plans)) - 1]))

    async def fake_verify(goal, llm_func):
        verifies.append(goal)
        return verdicts[min(len(verifies), len(verdicts)) - 1]

    async def fake_todos(goal, shot):
        return ["pause the thing"]

    async def fake_update(*a, **k):
        return 0, 0

    monkeypatch.setattr(screen_mod, "capture_screenshot_base64", lambda: "zz")
    monkeypatch.setattr(screen_mod, "get_active_window", lambda: "zz window")
    monkeypatch.setattr(screen_mod, "get_open_windows", lambda: ["zz window"])
    monkeypatch.setattr(llm_mod, "get_vision_response", fake_plan)
    monkeypatch.setattr(agent, "_verify_goal", fake_verify)
    monkeypatch.setattr(agent, "_generate_initial_todos", fake_todos)
    monkeypatch.setattr(agent, "_update_todos_after_batch", fake_update)
    monkeypatch.setattr(agent, "execute_all_actions", lambda actions: ["ok"])
    monkeypatch.setattr(agent, "_check_abort", lambda: False)
    monkeypatch.setattr(config, "RECOVERY_CHECKPOINT_ENABLED", False, raising=False)
    agent._task_state.reset()

    async def llm_func(*a, **k):
        return ""

    reply = asyncio.run(agent._run_computer_task_inner("zz the thing", llm_func))
    return reply, prompts, verifies


YES = {"achieved": True, "result": "It is paused.", "remaining": ""}
NO = {"achieved": False, "result": "", "remaining": "the zzbutton is still showing"}


def test_a_done_claim_the_screen_confirms_ends_the_task_at_once(monkeypatch):
    reply, prompts, verifies = drive(monkeypatch, [CLAIM], [YES])
    assert reply == "It is paused."
    assert len(prompts) == 1 and len(verifies) == 1


def test_two_rejected_claims_in_a_row_stop_the_loop_and_say_it_is_unconfirmed(monkeypatch):
    tracker = SimpleNamespace(action_outcome="skipped", error_class="")
    token = telemetry.set_current_tracker(tracker)
    try:
        reply, prompts, _ = drive(monkeypatch, [CLAIM], [NO])
    finally:
        telemetry.reset_current_tracker(token)
    assert reply == "I couldn't confirm that worked: the zzbutton is still showing."
    assert len(prompts) == 2
    assert tracker.action_outcome == "uncertain"


# Seen live: asked to click a button that did not exist, it said "I think
# that's done" while the screen check said there was no such button.


@pytest.mark.parametrize("remaining,said", [
    ("Pad has no 'Publish' button. The user needs to say what to do.",
     "I couldn't confirm that worked: Pad has no 'Publish' button."),
    ("", "I couldn't confirm that worked."),
    (None, "I couldn't confirm that worked."),
])
def test_the_reply_says_what_the_screen_check_saw(monkeypatch, remaining, said):
    reply, _, _ = drive(monkeypatch, [CLAIM], [{**NO, "remaining": remaining}])
    assert reply == said


def test_a_long_reason_is_cut_short(monkeypatch):
    reply, _, _ = drive(monkeypatch, [CLAIM], [{**NO, "remaining": "zz " * 200}])
    assert len(reply) < 200


def test_what_the_screen_says_is_missing_reaches_the_next_plan(monkeypatch):
    _, prompts, _ = drive(monkeypatch, [CLAIM], [NO])
    assert NO["remaining"] not in prompts[0] and NO["remaining"] in prompts[1]


def test_a_plan_with_actions_between_two_claims_starts_the_count_again(monkeypatch):
    reply, prompts, _ = drive(monkeypatch, [CLAIM, ACT, CLAIM, CLAIM], [NO])
    assert reply == "I couldn't confirm that worked: the zzbutton is still showing."
    assert len(prompts) == 4


@pytest.mark.parametrize("done", [False, "false", "true", None])
def test_only_a_real_true_is_a_claim(monkeypatch, done):
    plan = {"thinking": "hm", "actions": [], "done": done}
    reply, prompts, _ = drive(monkeypatch, [plan], [NO])
    assert len(prompts) == agent.MAX_LOOPS
    assert reply.startswith("I wasn't able to")


def test_a_claim_that_still_has_actions_runs_them_instead(monkeypatch):
    """`done` beside actions means "these finish it": nothing is decided until
    they have run."""
    plan = dict(ACT, done=True)
    _, prompts, verifies = drive(monkeypatch, [plan], [YES])
    assert len(prompts) == agent.MAX_LOOPS          # the TODO never closed
    assert len(verifies) == 1                       # only the final verification


def test_a_claim_whose_only_action_is_another_screenshot_is_still_a_claim(monkeypatch):
    """`screenshot_and_continue` changes nothing on screen, and the verifier
    takes its own fresh screenshot anyway."""
    plan = {"thinking": "let me confirm", "done": True,
            "actions": [{"type": "screenshot_and_continue"}]}
    reply, prompts, _ = drive(monkeypatch, [plan], [YES])
    assert reply == "It is paused." and len(prompts) == 1


# ─── The media check ─────────────────────────────────────────────────────────


def test_now_playing_is_read_through_winsdk(monkeypatch):
    import winsdk.windows.media.control as wmc

    class Session:
        source_app_user_model_id = "zz.exe"

        async def try_get_media_properties_async(self):
            return SimpleNamespace(title="Zz Song", artist="Zz Band")

        def get_playback_info(self):
            return SimpleNamespace(playback_status=4)

    class Manager:
        @staticmethod
        async def request_async():
            return SimpleNamespace(get_current_session=lambda: Session())

    monkeypatch.setattr(wmc, "GlobalSystemMediaTransportControlsSessionManager", Manager)
    assert verifier._get_now_playing() == {
        "title": "Zz Song", "artist": "Zz Band", "app": "zz.exe", "is_playing": True}


def verify(monkeypatch, goal, playing, title):
    """The real `_verify_goal` with a fixed media session and screen verdict."""
    async def screen_verdict(*a, **k):
        return '{"achieved": true, "result": "from the screen", "remaining": ""}'

    monkeypatch.setattr(screen_mod, "get_active_window", lambda: "zz window")
    monkeypatch.setattr(screen_mod, "capture_screenshot_base64", lambda: None)
    monkeypatch.setattr(screen_mod, "describe_screen_for_llm", lambda: "zz")
    monkeypatch.setattr(contracts_mod, "ask_for_agent_verify", screen_verdict)
    monkeypatch.setattr(verifier, "_get_now_playing",
                        lambda: {"title": title, "artist": "", "app": "zz", "is_playing": playing})

    async def llm_func(*a, **k):
        return ""

    return asyncio.run(verifier._verify_goal(goal, llm_func))


@pytest.mark.parametrize("goal,playing,title", [
    ("pause the video i am watching", False, "Zz Song"),      # paused, unrelated title
    ("pause the video i am watching", True, "Zz video"),      # still playing, word matches
    ("pause the song that is playing", False, "Zz Song"),
    ("play the next video", True, "Zz video"),
    ("play some music", True, "Zz Song"),                     # nothing in the goal to match
    ("play zzballad", True, "Zz Song"),
])
def test_the_media_session_never_decides_against_or_judges_a_non_play_goal(
        monkeypatch, goal, playing, title):
    assert verify(monkeypatch, goal, playing, title)["result"] == "from the screen"


@pytest.mark.parametrize("playing", [True, False])
def test_the_media_session_still_confirms_the_song_a_play_goal_named(monkeypatch, playing):
    res = verify(monkeypatch, "play zzballad", playing, "Zzballad")
    assert res["achieved"] is True and "Zzballad" in res["result"]
