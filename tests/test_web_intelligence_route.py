"""Questions about the watched tab reach `web_intelligence` without the classifier.

The sentences in `TAKEN` are the ones a live test sent to web search, to a page
fetch and to setup. No model, no socket, no desktop.

Run with:  py -3.11 -m pytest tests/test_web_intelligence_route.py -v
"""
from __future__ import annotations

import ast
import asyncio
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from assistant.actions import web_intelligence as wi  # noqa: E402
from assistant.automation.web_intelligence import route, session  # noqa: E402

TAKEN = (
    "why does the upgrade cost go up on this page?",
    "why does the upgrade cost go up in this game?",
    "why does the upgrade cost go up in this game? use web intelligance",
    "where is the upgrade cost calculated on this page?",
    "So, why does this site reload the cart",
    "how is the score worked out in this game",
    "use web intelligence: why does the price change",
)

LEFT = (
    "why does the upgrade cost go up?",
    "what failed on this page?",
    "where is the save button on this page",
    "summarize this page",
    "open this site",
    "set up web intelligence",
    "stop watching",
    "why is the sky blue",
    "why does this page reload and then open notepad",
    "why does this page reload; delete my notes",
    "why does this page\nreload",
    "why does this page " + "x" * 300,
    "",
)


def _claims(text, monkeypatch, state="recording"):
    async def fake():
        if state is None:
            raise session.NotConnected()
        return {"state": state}

    monkeypatch.setattr(session, "watch_state", fake)
    return asyncio.run(route.claims(text))


@pytest.mark.parametrize("text", TAKEN)
def test_a_question_about_the_watched_tab_is_taken(text, monkeypatch):
    assert _claims(text, monkeypatch) is True


@pytest.mark.parametrize("text", LEFT)
def test_everything_else_is_left_to_the_classifier(text, monkeypatch):
    assert _claims(text, monkeypatch) is False


def test_no_add_on_takes_nothing(monkeypatch):
    assert _claims(TAKEN[0], monkeypatch, None) is False


def test_with_nothing_watched_only_browser_words_are_taken(monkeypatch):
    # "on this page" is told that nothing is watched; "this game" may be one
    # on the desktop.
    assert _claims(TAKEN[0], monkeypatch, "idle") is True
    assert _claims(TAKEN[1], monkeypatch, "idle") is False


def test_naming_the_feature_is_enough_with_nothing_watched(monkeypatch):
    assert _claims(TAKEN[2], monkeypatch, "idle") is True
    assert _claims(TAKEN[2], monkeypatch, None) is False


@pytest.mark.parametrize("said, explained", (
    ("why does the upgrade cost go up? use web intelligence", True),
    ("set up web intelligence", False),
))
def test_setup_with_a_question_in_it_is_answered(said, explained, monkeypatch):
    asked = []

    async def fake_explain(question):
        asked.append(question)
        return "explained"

    monkeypatch.setattr(wi, "_explain", fake_explain)
    monkeypatch.setattr(wi, "_setup", lambda replace: "setup steps")
    reply = asyncio.run(wi.handle_web_intelligence(
        {"mode": "setup", "question": said}, llm_response=said))
    assert reply == ("explained" if explained else "setup steps")
    assert asked == ([said] if explained else [])


def test_the_turn_pipeline_asks_before_the_classifier():
    tree = ast.parse((_ROOT / "assistant" / "main.py").read_text(encoding="utf-8"))
    calls = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if name in ("claims", "detect_intent"):
                calls.setdefault(name, node.lineno)
    assert calls["claims"] < calls["detect_intent"]


@pytest.mark.parametrize("said", (
    "forget what you sent", "Forget what you sent.", "drop what you just sent",
    "okay, forget everything you sent to the model",
))
def test_forgetting_what_was_sent_is_ours_while_something_is_held(
        said, monkeypatch):
    monkeypatch.setattr(route.sent, "current", lambda: object())
    assert route.forgets_sent(said) is True
    monkeypatch.setattr(route.sent, "current", lambda: None)
    assert route.forgets_sent(said) is False


@pytest.mark.parametrize("said", (
    "forget what I said", "forget about my address",
    "delete what you sent to mom", "forget what you sent to mom",
    "show me what you sent",
))
def test_other_forgetting_stays_with_memory(said, monkeypatch):
    monkeypatch.setattr(route.sent, "current", lambda: object())
    assert route.forgets_sent(said) is False


def test_the_memory_rules_are_asked_after_the_forget_check():
    src = (_ROOT / "assistant" / "main.py").read_text(encoding="utf-8")
    assert (src.index("_webintel_route.forgets_sent(")
            < src.index("regex_router.pre_route(intent_input)"))
