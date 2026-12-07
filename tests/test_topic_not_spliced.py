"""The classifier reads the user's words, not an edited copy of them (KI-16).

Live, 2026-12-07: after "cancel all reminders", the turn
"Reply with exactly this: Done. ..." reached the classifier as
"Reply with exactly all reminders: Done. ..." and ran a cancel-all. The topic
is a hint beside the text, never a replacement inside it.

Run with:  py -3.11 -m pytest tests/test_topic_not_spliced.py -v
"""
import os
import pathlib
import sys

import pytest

# Before `assistant.main` is imported: it opens the real debug.log for writing.
os.environ["DEBUG_LOG"] = "false"

_ROOT = pathlib.Path(__file__).resolve().parent.parent
for _p in (_ROOT, _ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

# The 6a.5 harness: one real turn through main.py with only the edges stubbed.
from test_6a5_predispatch_gate import turn, _local_grants  # noqa: E402,F401

_SAID = "Reply with exactly this: Done."


@pytest.mark.asyncio
async def test_a_pronoun_is_not_replaced_before_classification(
        turn, monkeypatch):
    from assistant import main as main_mod
    from assistant.intent import IntentResult
    from assistant.topic_tracker import TopicTracker

    tracker = TopicTracker()
    tracker._stack = [("all reminders", "NOUN_CHUNK", 0)]
    assert tracker.resolve_query(_SAID) != _SAID, (
        "this sentence is no longer one the resolver would rewrite, so the "
        "test below would pass for the wrong reason")
    monkeypatch.setattr(main_mod, "_get_topic_tracker", lambda: tracker)

    seen: list[tuple[str, str]] = []

    async def _detect(text, *a, **k):
        seen.append((text, k.get("topic_hint")))
        return IntentResult(intent="get_time", response="", params={})

    monkeypatch.setattr(main_mod, "detect_intent", _detect)
    monkeypatch.setattr(main_mod.regex_router, "pre_route", lambda t: None)

    await turn(_SAID, _local_grants(), source="chat")

    assert seen == [(_SAID, "Active topic: all reminders")]


@pytest.mark.asyncio
async def test_the_prompt_carries_the_topic_beside_the_exact_words(
        monkeypatch):
    from assistant import intent

    prompts: list[str] = []

    async def _ask(prompt, *a, **k):
        prompts.append(prompt)
        return '{"intent": "small_talk", "params": {}}'

    monkeypatch.setattr(intent.llm, "ask_for_intent", _ask)

    await intent.detect_intent(
        "search for it", topic_hint="Active topic: octopuses")

    said, _, note = prompts[0].partition("\n")
    assert said == "User said: search for it"
    assert "Active topic: octopuses" in note
    assert "only" in note, "the topic is offered without a limit on its use"
