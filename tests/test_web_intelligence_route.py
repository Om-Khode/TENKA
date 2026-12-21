"""Questions about the watched tab reach `web_intelligence` without the classifier.

The sentences in `TAKEN` are the ones a live test sent to web search, to a page
fetch and to setup. The last section sends sentences through a real turn in
`main.py`, with its edges stubbed. No model, no socket, no desktop.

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
    return asyncio.run(route.claims(text, at_this_machine=True))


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
    assert route.forgets_sent(said, at_this_machine=True) is True
    monkeypatch.setattr(route.sent, "current", lambda: None)
    assert route.forgets_sent(said, at_this_machine=True) is False


@pytest.mark.parametrize("said", (
    "forget what I said", "forget about my address",
    "delete what you sent to mom", "forget what you sent to mom",
    "show me what you sent",
))
def test_other_forgetting_stays_with_memory(said, monkeypatch):
    monkeypatch.setattr(route.sent, "current", lambda: object())
    assert route.forgets_sent(said, at_this_machine=True) is False


# ─── only for the person at this machine ─────────────────────────────────────
#
# Whether a sentence is claimed says whether a watch is running, or a record of
# what was sent is held. A paired phone must not learn either: the sentences
# are claimed only for a turn at this machine, before anything is asked.

@pytest.mark.parametrize("here", [False, None, 1, "True"])
def test_a_question_from_elsewhere_is_not_claimed_and_nothing_is_asked(here, monkeypatch):
    asked = []

    async def fake():
        asked.append(True)
        return {"state": "recording"}

    monkeypatch.setattr(session, "watch_state", fake)
    assert asyncio.run(route.claims(TAKEN[0], at_this_machine=here)) is False
    assert asked == [], "the add-on was asked for a turn not at this machine"
    assert asyncio.run(route.claims(TAKEN[0], at_this_machine=True)) is True, "control"


@pytest.mark.parametrize("here", [False, None, 1, "True"])
def test_forgetting_what_was_sent_is_not_claimed_from_elsewhere(here, monkeypatch):
    looked = []

    def current():
        looked.append(True)
        return object()

    monkeypatch.setattr(route.sent, "current", current)
    assert route.forgets_sent("forget what you sent", at_this_machine=here) is False
    assert looked == [], "the record was looked at for a turn not at this machine"
    assert route.forgets_sent("forget what you sent", at_this_machine=True) is True, "control"


def test_the_turn_pipeline_passes_where_the_turn_came_from():
    """Both calls in main.py say `at_this_machine` -- the pipeline's own
    parameter, not a constant."""
    tree = ast.parse((_ROOT / "assistant" / "main.py").read_text(encoding="utf-8"))
    found = {}
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("claims", "forgets_sent")
                and getattr(node.func.value, "id", "") == "_webintel_route"):
            kw = {k.arg: k.value for k in node.keywords}
            found[node.func.attr] = kw.get("at_this_machine")
    assert set(found) == {"claims", "forgets_sent"}, f"walked {found}"
    for name, value in found.items():
        assert isinstance(value, ast.Name) and value.id == "at_this_machine", name


def test_the_memory_rules_are_asked_after_the_forget_check():
    src = (_ROOT / "assistant" / "main.py").read_text(encoding="utf-8")
    assert (src.index("_webintel_route.forgets_sent(")
            < src.index("regex_router.pre_route(intent_input)"))


# ─── through a real turn: main.py's routing, not only its order ──────────────
#
# The two text checks above pin statement order. These send the sentence
# through `process_text_from_queue` (edges stubbed: `test_6a5_predispatch_gate`'s
# harness) and read what reached which handler. `get_time` stands in for any
# other route -- the classifier's answer, or a regex rule such as the memory
# rules that "forget what you sent" would otherwise reach.

from tests.test_6a5_predispatch_gate import turn  # noqa: E402,F401
from tests.test_web_intelligence_live_turn import handler  # noqa: E402,F401


@pytest.fixture
def elsewhere(monkeypatch):
    """The stand-in route's handler, recording what reached it."""
    from assistant.actions.registry import tool_registry
    calls: list = []

    async def _record(params, llm_response="", bridge=None, **kw):
        calls.append(params)
        return "it is noon"

    monkeypatch.setitem(tool_registry._entries, "get_time", _record)
    return calls


async def _say(monkeypatch, text, *, claims, regex=None, here=True):
    import assistant.actions as actions
    from assistant import main as m
    from assistant.intent import IntentResult

    async def _detect(*a, **k):
        return IntentResult(intent="get_time", response="", params={"via": "classifier"})

    async def _claims(t, *, at_this_machine):
        return claims and at_this_machine is True

    monkeypatch.setattr(m, "detect_intent", _detect)
    monkeypatch.setattr(
        m.regex_router, "pre_route",
        lambda t: (IntentResult(intent="get_time", response="", params={"via": regex})
                   if regex else None))
    monkeypatch.setattr(route, "claims", _claims)

    class _Bridge:
        async def send_command(self, *a, **k):
            pass

        async def send_thought(self, *a, **k):
            pass

    await asyncio.wait_for(m.process_text_from_queue(
        "stt", text, _Bridge(), grants=actions.LOCAL_GRANTS,
        principal=actions.LOCAL_PRINCIPAL, raise_context=actions.LOCAL_RAISE_CONTEXT,
        at_this_machine=here), 30)


QUESTION = "why does the upgrade cost go up on this page"


@pytest.mark.asyncio
async def test_a_claimed_question_reaches_the_handler_as_explain_with_its_words(
        turn, monkeypatch, handler, elsewhere):
    await _say(monkeypatch, QUESTION, claims=True)
    assert [c["params"] for c in handler] == [{"mode": "explain", "question": QUESTION}]
    assert elsewhere == [], "the classifier was asked as well"


@pytest.mark.asyncio
async def test_an_unclaimed_sentence_is_left_to_the_classifier(
        turn, monkeypatch, handler, elsewhere):
    await _say(monkeypatch, "what time is it", claims=False)
    assert handler == []
    assert elsewhere == [{"via": "classifier"}], "control: the turn never dispatched"


@pytest.mark.asyncio
async def test_a_claim_never_overrides_a_regex_route(turn, monkeypatch, handler, elsewhere):
    await _say(monkeypatch, QUESTION, claims=True, regex="rule")
    assert handler == []
    assert elsewhere == [{"via": "rule"}]


@pytest.mark.asyncio
async def test_forgetting_what_was_sent_reaches_the_handler_before_the_memory_rules(
        turn, monkeypatch, handler, elsewhere):
    sent = route.sent
    sent.remember("q", 1.0, (sent.SentPiece("text", None),))
    try:
        await _say(monkeypatch, "forget what you sent", claims=False, regex="memory")
    finally:
        sent.drop()
    assert [c["params"] for c in handler] == [{"mode": "forget_sent"}]
    assert elsewhere == [], "the memory rules took it"


@pytest.mark.asyncio
async def test_with_nothing_sent_forgetting_is_the_memory_rules_again(
        turn, monkeypatch, handler, elsewhere):
    route.sent.drop()
    await _say(monkeypatch, "forget what you sent", claims=False, regex="memory")
    assert handler == []
    assert elsewhere == [{"via": "memory"}]


@pytest.mark.asyncio
async def test_a_turn_not_at_this_machine_never_reaches_the_handler_through_the_route(
        turn, monkeypatch, handler, elsewhere):
    """The real `forgets_sent` and a claiming `claims` stand-in that honours
    the flag: from elsewhere both sentences go where they would without Web
    Intelligence."""
    sent = route.sent
    sent.remember("q", 1.0, (sent.SentPiece("text", None),))
    try:
        await _say(monkeypatch, "forget what you sent", claims=False, regex="memory", here=False)
        await _say(monkeypatch, QUESTION, claims=True, here=False)
    finally:
        sent.drop()
    assert handler == []
    assert elsewhere == [{"via": "memory"}, {"via": "classifier"}]
