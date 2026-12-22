"""`web_intelligence` explain: the one place page content leaves the PC.

The person asks why or where a watched page does something. A model turns
their words into search terms, the add-on searches what it recorded, and a
model explains from the pieces. The gate is the product. Pinned here, with
both model contracts faked and everything handed to them recorded:

  - **a piece that is not public, or may hold a secret, reaches no model
    without a yes** -- checked against every call, not the last one;
  - the yes counts only from a live turn by the person at this machine: a
    device over a tunnel (with or without its own principal), an offer replay,
    a turn that never said it was here, another principal -- each sends
    nothing. Nothing else can reach the answer at all (swept);
  - no, a timeout, an unrelated reply, Stop, and a watch that ended or was
    replaced all send nothing;
  - no address reaches any model call; neither model is given a tool, and
    what the explaining one writes is text, never a command;
  - the file and line said come from the add-on; one the model invents is
    not repeated; a reply never quotes a piece that needed a yes;
  - junk or empty search words, and nothing found, end in "I couldn't find
    it" within three rounds; a watch that ended is said as that;
  - ESC stops between rounds;
  - a turn whose reply carries page text is saved `page_derived`, its reply
    is spoken but never logged, and no suspended plan is resumed with it.

Run with:  py -3.11 -m pytest tests/test_web_intelligence_explain.py -v
"""
from __future__ import annotations

import ast
import asyncio
import contextlib
import logging
import pathlib
import sys
import time
import warnings

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import assistant.actions as actions  # noqa: E402
from assistant.actions import web_intelligence as wi  # noqa: E402
from assistant.automation.web_intelligence import explain as ex  # noqa: E402
from assistant.automation.web_intelligence import gate, sent, session  # noqa: E402
from assistant.core import private_output  # noqa: E402
from assistant.core import webintel_protocol as proto  # noqa: E402
from assistant.core.abort import abort  # noqa: E402
from assistant.core.capabilities import Capability  # noqa: E402
from assistant.io.api import webintel_ws  # noqa: E402

# The harness that runs one real turn through main.py, edges stubbed.
from tests.test_6a5_predispatch_gate import turn  # noqa: E402,F401

# Text only a page could have written. Planted in every field a page controls.
MARK = "ZQXPAGETEXT"
# An obviously fake key, assembled at run time so no key-shaped literal sits
# in a public repo. The redactor catches it by its `apiKey =` label.
FAKE_KEY = "NOT" + "REAL" + "-fake-" + "x9" * 6
SECRET = 'const apiKey = "' + FAKE_KEY + '";'
PAGE_URL = "https://shop.example/cart?session=ZQXURL"
EXPLANATION = "Each level doubles the cost of the next upgrade."


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 10))


def watch(state="recording", started=1000):
    if state == "idle":
        return {"state": "idle", "tabId": None, "pageUrl": None,
                "startedAt": None, "grantedHosts": [], "missedHosts": []}
    return {"state": state, "tabId": 7, "pageUrl": PAGE_URL,
            "startedAt": started, "grantedHosts": ["shop.example"],
            "missedHosts": []}


def result(public=True, window_extra="", name="app.js", line=12, snippet=None):
    piece = snippet or f"function upgradeCost(level) {{ /* {MARK} */ return base * 2; }}"
    return {"fileId": 3, "fileName": name, "type": "script", "line": line,
            "column": 5, "snippet": piece,
            "scanWindow": window_extra + piece + "\n",
            "public": public, "reason": "public" if public else "address has a query"}


def found(*results, truncated=False, skipped=None):
    return {"watching": True, "results": list(results), "truncated": truncated,
            "skipped": skipped or {"tooLarge": 0, "binary": 0, "notText": 0,
                                   "unfinished": 0}}


NOTHING = found()
ENDED = {"watching": False, "results": [], "truncated": False,
         "skipped": {"tooLarge": 0, "binary": 0, "notText": 0, "unfinished": 0}}


class FakeAddon:
    """Answers from a script; records every call with its parameters.

    `status` is a list consumed one per call (the last one repeats);
    `searches` likewise for `search`, and may hold an exception."""

    def __init__(self, status=None, searches=None):
        self.status = list(status or [watch()])
        self.searches = list(searches or [])
        self.calls: list[tuple[str, dict]] = []
        self.on_search = None

    async def call(self, method, params=None, *, timeout=None):
        self.calls.append((method, dict(params or {})))
        if method == proto.Rpc.WATCH_STATUS:
            return self.status.pop(0) if len(self.status) > 1 else self.status[0]
        if method == proto.Rpc.WATCH_STOP:
            self.status = [watch("idle")]
            return watch("idle")
        if method == proto.Rpc.SEARCH:
            if self.on_search:
                self.on_search()
            answer = self.searches.pop(0) if len(self.searches) > 1 else self.searches[0]
            if isinstance(answer, BaseException):
                raise answer
            return answer
        raise AssertionError(f"unexpected call {method}")

    def searched(self):
        return [p["terms"] for m, p in self.calls if m == proto.Rpc.SEARCH]


@pytest.fixture
def addon(monkeypatch):
    holder: dict = {"conn": None}
    monkeypatch.setattr(webintel_ws, "current_connection", lambda: holder["conn"])

    def install(**kw):
        holder["conn"] = FakeAddon(**kw)
        return holder["conn"]
    return install


class Models:
    """Both contracts the feature uses, faked, with everything handed to them.
    Every other model entry point raises."""

    def __init__(self):
        self.plans: list[dict] = []
        self.syntheses: list[dict] = []
        self.terms = [['{"terms": ["upgradeCost", "baseCost"]}']]
        self.explanation = EXPLANATION
        self.on_plan = None

    def all_text(self) -> str:
        parts = []
        for call in self.plans + self.syntheses:
            parts.append(call["prompt"])
            parts.extend(str(v) for v in call["kwargs"].values())
        return "\n".join(parts)


@pytest.fixture
def models(monkeypatch):
    import assistant.llm.contracts as contracts
    import assistant.llm.router as router
    from assistant.llm.providers.base import is_sensitive

    m = Models()

    def _boom(name):
        async def _f(*a, **k):
            raise AssertionError(f"model called: {name}")
        return _f

    names = [n for n in dir(contracts) if n.startswith("ask_")]
    assert names, "walked nothing"
    for n in names:
        monkeypatch.setattr(contracts, n, _boom(n))
    monkeypatch.setattr(router, "get_llm_response", _boom("get_llm_response"))

    async def _plan(prompt, **kwargs):
        m.plans.append({"prompt": prompt, "kwargs": kwargs,
                        "sensitive": is_sensitive()})
        if m.on_plan:
            m.on_plan()
        batch = m.terms.pop(0) if len(m.terms) > 1 else m.terms[0]
        return batch[0]

    async def _synth(prompt, **kwargs):
        m.syntheses.append({"prompt": prompt, "kwargs": kwargs,
                            "sensitive": is_sensitive()})
        if isinstance(m.explanation, BaseException):
            raise m.explanation
        return m.explanation

    monkeypatch.setattr(contracts, "ask_for_plan", _plan)
    monkeypatch.setattr(contracts, "ask_for_synthesis", _synth)
    return m


@pytest.fixture
def cards(monkeypatch):
    from assistant.io import ui_bus as bus_mod

    class _Bus(bus_mod.UiBus):
        """A real bus (a turn reaches many of its methods), recording the
        private cards and the closes."""

        def __init__(self):
            super().__init__()
            self.secrets: list[dict] = []
            self.closed: list[str] = []
            # The notch is up unless a test says otherwise; the bus's own
            # viewer check is what reads it.
            self.showing = True
            self.set_viewer(lambda: self.showing)

        def secret(self, card_id, kind, title, body, forbidden_dirs, **kw):
            self.secrets.append({"id": card_id, "title": title, "body": body})
            # Opened on the real bus too: which card is in front is its to say.
            super().secret(card_id, kind, title, body, forbidden_dirs, **kw)

        def close_card(self, card_id, reason):
            self.closed.append(card_id)
            super().close_card(card_id, reason)

        def shown(self, card_id):
            return [c["body"] for c in self.secrets if c["id"] == card_id]

    bus = _Bus()
    monkeypatch.setattr(bus_mod, "ui_bus", bus)
    # One bus, as in production: `pending` closes a question's attached card
    # on the bus it imported at start-up, so it must be this one too, or a
    # close made there is never seen here.
    import assistant.pending as pending_mod
    monkeypatch.setattr(pending_mod, "_ui_bus", bus)
    return bus


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    """The singletons this feature touches, reset around every test."""
    monkeypatch.setattr(private_output, "_session_private", False)
    abort.reset()
    actions.pending_web_snippet._payload = None
    actions.pending_web_snippet._principal = None
    p = actions.set_principal(actions.LOCAL_PRINCIPAL)
    h = private_output.begin_turn_history()
    yield
    private_output.end_turn_history(h)
    actions.current_principal.reset(p)
    actions.pending_web_snippet._payload = None
    abort.reset()
    assert not abort.has_tasks(), "a task was left registered with ESC"


def explain(question="where is the upgrade cost set"):
    return run(wi.handle_web_intelligence({"mode": "explain"}, question))


def answer(text):
    return run(wi.handle_pending_web_snippet(text))


def held():
    return actions.pending_web_snippet.payload


# ─── the gate ────────────────────────────────────────────────────────────────

def test_a_public_clean_piece_is_explained_from_the_fence(addon, models, cards):
    addon(searches=[found(result())])
    reply = explain()
    assert len(models.syntheses) == 1
    sent = models.syntheses[0]
    assert MARK in sent["prompt"], "the piece never reached the model"
    assert "BEGIN-" in sent["prompt"] and "untrusted_piece_1" in sent["prompt"]
    assert "where is the upgrade cost set" in sent["prompt"]
    assert sent["sensitive"], "the call was not marked sensitive"
    assert EXPLANATION in reply and "app.js, line 12" in reply
    assert held() is None


def test_a_non_public_piece_reaches_no_model_without_a_yes(addon, models, cards):
    addon(searches=[found(result(public=False))])
    reply = explain()
    assert models.syntheses == []
    assert MARK not in models.all_text()
    assert reply == ex.NEEDS_YES
    assert held() is not None
    card = cards.shown(wi.SNIPPETS_CARD)
    assert card and MARK in card[0] and gate.NOT_PUBLIC in card[0]


def test_a_secret_just_outside_the_piece_still_asks(addon, models, cards):
    addon(searches=[found(result(window_extra=SECRET + "\n"))])
    reply = explain()
    assert models.syntheses == [] and reply == ex.NEEDS_YES
    assert gate.MAY_HOLD_SECRET in cards.shown(wi.SNIPPETS_CARD)[0]


def test_one_private_piece_holds_back_the_public_ones_too(addon, models, cards):
    addon(searches=[found(result(), result(public=False, name="b.js", line=3))])
    assert explain() == ex.NEEDS_YES
    assert models.syntheses == []


def test_the_model_call_refuses_an_unapproved_piece_on_its_own(models):
    """The second line of the decision: `_explain_from` refuses even if the
    caller forgot to ask."""
    p = gate.Place(name="a.js", line=1, column=1, snippet=MARK, reason=gate.NOT_PUBLIC)
    with pytest.raises(ex.NotApproved):
        run(ex._explain_from("q", (p,), approved=False))
    assert models.syntheses == []
    run(ex._explain_from("q", (p,), approved=True))
    assert len(models.syntheses) == 1


def test_no_address_reaches_any_model_call(addon, models, cards):
    piece = f"fetch('https://api.example/v1/cost?k={MARK}'); src='//cdn.example/x.js'"
    addon(status=[watch()],
          searches=[NOTHING, found(result(snippet=piece, name="https:x.js"))])
    models.terms = [['{"terms": ["https://api.example/x", "upgradeCost"]}'],
                    ['{"terms": ["costTable"]}']]
    run(wi.handle_web_intelligence(
        {"mode": "explain"}, "why does https://shop.example/cart?id=1 or www.shop.example cost so much"))
    text = models.all_text()
    assert models.plans and models.syntheses, "no model call -- the test proves nothing"
    for shape in ("://", "www.", "//cdn", "shop.example", "ZQXURL"):
        assert shape not in text, f"{shape!r} reached a model"


def test_a_term_that_is_an_address_is_never_searched_for(addon, models, cards):
    conn = addon(searches=[found(result())])
    models.terms = [['{"terms": ["https://api.example/x", "www.a.example", "upgradeCost"]}']]
    explain()
    assert conn.searched() == [["upgradeCost"]]


def test_neither_model_is_given_a_tool(addon, models, cards):
    addon(searches=[found(result())])
    explain()
    allowed = {"system_prompt", "max_tokens", "temperature", "json_mode"}
    for call in models.plans + models.syntheses:
        assert set(call["kwargs"]) <= allowed, call["kwargs"]


def test_the_search_words_model_sees_nothing_from_the_page(addon, models, cards):
    addon(searches=[NOTHING, found(result())])
    models.terms = [['{"terms": ["costOne"]}'], ['{"terms": ["costTwo"]}']]
    explain()
    assert len(models.plans) == 2
    for call in models.plans:
        assert MARK not in call["prompt"] and "app.js" not in call["prompt"]


# ─── the answer to "send it?" ────────────────────────────────────────────────

def _arm(addon, models, cards, **kw):
    conn = addon(searches=[found(result(public=False))], **kw)
    assert explain() == ex.NEEDS_YES and held() is not None
    assert models.syntheses == []
    # Open now, so a later "it is not open" is evidence that something closed
    # it. (`wi.SNIPPETS_CARD in cards.closed` is not: every question closes
    # that id before it asks, so it was always in the list.)
    assert cards.is_open(wi.SNIPPETS_CARD), "the pieces card never opened"
    return conn


def test_yes_sends_it_and_the_reply_never_quotes_it(addon, models, cards):
    _arm(addon, models, cards)
    models.explanation = f"It reads {MARK} and doubles it. {SECRET}"
    reply = answer("yes")
    assert len(models.syntheses) == 1 and MARK in models.syntheses[0]["prompt"]
    assert reply.startswith(ex.EXPLAINED_PRIVATELY) and "line 12" in reply
    # A file that is not public is not named aloud: the reply may be spoken by
    # an online voice. Its name is on the private card.
    assert "app.js" not in reply and ex.PRIVATE_FILE in reply
    assert MARK not in reply and FAKE_KEY not in reply
    assert MARK in cards.shown(wi.EXPLAIN_CARD)[0], "the explanation is not on the card"
    assert "app.js" in cards.shown(wi.EXPLAIN_CARD)[0], "the name is on no card"
    assert private_output.session_has_private()
    assert private_output.kept_out_of_history()
    assert held() is None


# A card the person approves is the text that is sent: the same function
# (`gate.for_model`) on both, so an address the card shows is one the model gets.
ADDRESS_IN_PIECE = "https://api.example/v1/cost?k=ZQXADDR"
PIECE_WITH_ADDRESS = f"fetch('{ADDRESS_IN_PIECE}'); /* {MARK} */ return base * 2;"


def three_pieces():
    """No file name, an address in the text, and a public piece with neither:
    one of each kind, in an order that puts no kind first or last."""
    return found(
        result(public=False, name=None, line=3, snippet=f"nameless {MARK}-A"),
        result(public=False, name="b.js", line=40, snippet=PIECE_WITH_ADDRESS),
        result(public=True, name="c.js", line=7, snippet=f"public {MARK}-C"))


def card_for(places, texts):
    """The whole card, written out from the rule and not by `_places_card`: for
    each piece its column and, if it needs a yes, why; then the text as sent."""
    rows = []
    for p, text in zip(places, texts, strict=True):
        head = f"column {p.column}"
        if p.reason:
            head += f"  -- needs your yes: {p.reason}"
        rows.append(f"{head}\n{text}")
    return "\n\n".join(rows)


def _no_raw_address(text):
    for part in (ADDRESS_IN_PIECE, "api.example", "ZQXADDR"):
        assert part not in text, f"{part!r} is on the card"
    assert gate.ADDRESS in text


def test_the_card_is_each_piece_exactly_as_the_model_gets_it(addon, models, cards):
    sent.drop()
    addon(searches=[three_pieces()])
    assert explain() == ex.NEEDS_YES
    places = held().places
    assert len(places) == 3 and places[0].name is None and places[2].reason is None
    card = cards.shown(wi.SNIPPETS_CARD)[0]
    _no_raw_address(card)
    answer("yes")
    try:
        record = sent.current()
        assert record is not None and len(record.pieces) == 3, "nothing was sent"
        texts = [piece.text for piece in record.pieces]
        # Every piece, not the last one only: the whole card, from the sent texts.
        assert card == card_for(places, texts)
        assert "(name withheld)" in texts[0] and gate.ADDRESS in texts[1]
        assert all(text in models.syntheses[0]["prompt"] for text in texts)
        # The file and line are in the sent text, and the header does not say them twice.
        assert card.count("b.js") == 1 and card.count("line 40") == 1
    finally:
        sent.drop()


def test_every_card_that_shows_pieces_shows_them_as_sent(addon, models, cards):
    sent.drop()
    addon(searches=[three_pieces()])
    assert explain() == ex.NEEDS_YES
    places = held().places
    expected = card_for(places, [gate.for_model(p) for p in places])
    answer("no")
    assert cards.shown(wi.DETAILS_CARD)[-1] == expected
    addon(searches=[three_pieces()])
    assert explain() == ex.NEEDS_YES
    answer("yes")
    try:
        assert cards.shown(wi.EXPLAIN_CARD)[0] == EXPLANATION + "\n\n" + expected
    finally:
        sent.drop()


@pytest.mark.parametrize("text", ["no", "No.", "nope", "no thanks", "cancel"])
def test_no_sends_nothing_and_says_where(addon, models, cards, text):
    _arm(addon, models, cards)
    reply = answer(text)
    assert models.syntheses == []
    assert reply.startswith(ex.NOT_SENT) and "line 12" in reply
    assert "app.js" not in reply and ex.PRIVATE_FILE in reply
    assert "app.js" in cards.shown(wi.DETAILS_CARD)[-1], "the name is on no card"
    assert MARK not in reply
    assert held() is None and not cards.is_open(wi.SNIPPETS_CARD)
    assert private_output.kept_out_of_history()
    assert not private_output.session_has_private()


#: Sentences that open with, or contain, a word a yes is made of. Each is a
#: command or small talk; none is consent to send page text.
NOT_CONSENT = [
    "okay open youtube",
    "ok what time is it",
    "send me the weather",
    "send an email to sam",
    "sure is cold today",
    "do it later please",
    "go ahead and close this tab",
    "sure, but first tell me what the cookie banner does",
    "what happens if I say yes",
    "is it okay",
    "yes but only the public one",
    "hmm",
]


@pytest.mark.parametrize("text", NOT_CONSENT)
def test_anything_but_a_plain_answer_sends_nothing_and_lets_the_turn_go_on(
        addon, models, cards, text):
    """Nothing sent, the question dropped, and None -- so the pending loop
    hands the words on as an ordinary turn instead of swallowing them."""
    _arm(addon, models, cards)
    assert answer(text) is None
    assert models.syntheses == []
    assert held() is None and not cards.is_open(wi.SNIPPETS_CARD)


@pytest.mark.parametrize("text", ["yes", "Yes, please.", "okay", "go ahead", "sure"])
def test_a_plain_yes_is_consent(addon, models, cards, text):
    _arm(addon, models, cards)
    answer(text)
    assert len(models.syntheses) == 1


def test_the_consent_words_are_the_offer_sets():
    """One closed list of what counts as yes, shared with the offer answer --
    a second, looser list is how "okay open youtube" became consent."""
    import inspect
    from assistant.actions import pending_handlers
    src = inspect.getsource(wi.handle_pending_web_snippet)
    assert "_OFFER_ACCEPT" in src and "_answer_words" in src
    assert "go ahead and close this tab" not in pending_handlers._OFFER_ACCEPT


def test_it_is_not_asked_while_another_question_is_open(addon, models, cards):
    """Whichever pending row comes first in the loop would take this
    question's yes as its own."""
    other = actions.pending_offer
    other.set(object())
    try:
        addon(searches=[found(result(public=False))])
        assert explain() == wi.CANT_ASK_NOW
        assert held() is None and models.syntheses == []
        assert cards.shown(wi.SNIPPETS_CARD) == []
    finally:
        other.clear()


def test_a_timeout_sends_nothing(addon, models, cards):
    _arm(addon, models, cards)
    actions.pending_web_snippet._ts = time.time() - 61
    assert answer("yes") is None
    assert models.syntheses == []


@pytest.mark.parametrize("now", [watch("idle"), watch(started=2000)],
                         ids=["ended", "replaced"])
def test_a_yes_after_the_watch_ended_or_was_replaced_sends_nothing(
        addon, models, cards, now):
    conn = _arm(addon, models, cards)
    conn.status = [now]
    reply = answer("yes")
    assert reply == ex.WATCH_GONE
    assert models.syntheses == []


def test_stop_drops_what_was_held(addon, models, cards):
    _arm(addon, models, cards)
    run(wi.handle_web_intelligence({"mode": "stop"}))
    assert held() is None and not cards.is_open(wi.SNIPPETS_CARD)
    assert answer("yes") is None
    assert models.syntheses == []


def test_stop_drops_it_even_when_nothing_is_being_watched(addon, models, cards):
    conn = _arm(addon, models, cards)
    conn.status = [watch("idle")]
    run(wi.handle_web_intelligence({"mode": "stop"}))
    assert held() is None


@pytest.mark.parametrize("reply", ["yes", "no", "Yes?", "okay open youtube"])
def test_any_answer_takes_the_pieces_off_the_screen(addon, models, cards, reply):
    """The pieces are page text the person was asked about; once the question
    is answered -- whichever way -- they are not left on a card."""
    _arm(addon, models, cards)
    answer(reply)
    assert not cards.is_open(wi.SNIPPETS_CARD), "the pieces are still on a card"


def test_a_new_question_that_needs_no_yes_ends_the_one_waiting(addon, models, cards):
    """Otherwise a later "yes" would send the old question's pieces."""
    addon(searches=[found(result(public=False)), found(result())])
    assert explain() == ex.NEEDS_YES and held() is not None
    explain("where is the second thing set")
    assert len(models.syntheses) == 1
    assert held() is None, "the first question is still waiting for a yes"
    assert not cards.is_open(wi.SNIPPETS_CARD)
    assert answer("yes") is None
    assert len(models.syntheses) == 1, "a yes sent the old pieces"


def test_a_question_held_by_another_principal_is_neither_replaced_nor_shown(
        addon, models, cards):
    """The arm is refused (`try_arm` applies the owner check): the other
    question stays, nothing is asked, and no pieces go on a card."""
    state = actions.pending_web_snippet
    theirs = object()
    state.set(theirs, principal="device:other")
    try:
        addon(searches=[found(result(public=False))])
        assert explain() == wi.CANT_ASK_NOW
        assert state.owned_by("device:other") and state.payload is theirs, \
            "the other principal's question was replaced"
        assert cards.shown(wi.SNIPPETS_CARD) == []
        assert models.syntheses == []
    finally:
        state._payload = None
        state._principal = None


@pytest.mark.parametrize("failure", ["__LLM_UNAVAILABLE__", RuntimeError("provider down")],
                         ids=["unavailable", "raised"])
def test_a_model_that_fails_after_a_yes_still_marks_the_session_private(
        addon, models, cards, failure):
    """The piece left the PC before the model failed."""
    _arm(addon, models, cards)
    models.explanation = failure
    reply = answer("yes")
    assert len(models.syntheses) == 1
    assert reply.startswith(ex.MODEL_DOWN)
    assert private_output.session_has_private(), "a private piece was sent, unmarked"


def test_an_unusable_explanation_after_a_yes_still_marks_the_session_private(
        addon, models, cards):
    _arm(addon, models, cards)
    models.explanation = "NOT_FOUND"
    reply = answer("yes")
    assert len(models.syntheses) == 1
    assert reply.startswith(ex.NO_EXPLANATION)
    assert private_output.session_has_private(), "a private piece was sent, unmarked"


def test_a_public_send_does_not_mark_the_session_private(addon, models, cards):
    """The control for the two above: the mark follows the piece, not the
    failure."""
    addon(searches=[found(result())])
    models.explanation = "__LLM_UNAVAILABLE__"
    assert explain().startswith(ex.MODEL_DOWN)
    assert len(models.syntheses) == 1
    assert not private_output.session_has_private()


# ─── who may say yes: through main.py's real pending loop ────────────────────

async def _yes_turn(*, source, principal, at_this_machine=None, grants=None):
    from assistant import main as m

    class _Bridge:
        async def send_command(self, *a, **k):
            pass

        async def send_thought(self, *a, **k):
            pass

    kw = {} if at_this_machine is None else {"at_this_machine": at_this_machine}
    await asyncio.wait_for(m.process_text_from_queue(
        source, "yes", _Bridge(), grants=grants or actions.LOCAL_GRANTS,
        principal=principal, raise_context=actions.LOCAL_RAISE_CONTEXT, **kw), 30)


async def _arm_for(principal, addon, models, cards):
    addon(searches=[found(result(public=False))])
    token = actions.set_principal(principal)
    try:
        reply = await wi.handle_web_intelligence({"mode": "explain"}, "where is it")
    finally:
        actions.current_principal.reset(token)
    assert reply == ex.NEEDS_YES and models.syntheses == []
    assert actions.pending_web_snippet.owned_by(principal)


@pytest.fixture
def quiet_turn(turn, monkeypatch):
    """The real turn, with intent detection that never needs a model: a turn
    the pending loop does not claim falls through to small talk."""
    from assistant import main as m
    from assistant.intent import IntentResult

    async def _detect(*a, **k):
        return IntentResult(intent="small_talk", response="", params={})

    monkeypatch.setattr(m, "detect_intent", _detect)
    monkeypatch.setattr(m.regex_router, "pre_route", lambda t: None)
    return turn


@pytest.mark.asyncio
async def test_a_voice_yes_at_this_machine_sends_it(addon, models, cards, quiet_turn,
                                                    monkeypatch):
    """The permitted path, end to end: armed by voice, answered by voice. The
    reply names the add-on's file, so it is spoken `private` -- never logged."""
    from assistant import main as m
    speaks: list = []

    async def _speak(text, *a, **k):
        speaks.append(k.get("private"))

    monkeypatch.setattr(m.tts, "speak", _speak)
    await _arm_for(actions.LOCAL_PRINCIPAL, addon, models, cards)
    await _yes_turn(source="stt", principal=actions.LOCAL_PRINCIPAL,
                    at_this_machine=True)
    assert len(models.syntheses) == 1
    saved = [k for _, k in quiet_turn.saved]
    assert saved and saved[-1].get("page_derived") is True, saved
    assert not saved[-1].get("security_skip"), "a page turn is not a refusal"
    assert speaks == [True], speaks


@pytest.mark.asyncio
async def test_local_studio_can_answer_its_own_question(addon, models, cards, quiet_turn):
    await _arm_for("device:a", addon, models, cards)
    await _yes_turn(source="studio", principal="device:a", at_this_machine=True)
    assert len(models.syntheses) == 1


@pytest.mark.asyncio
async def test_the_same_device_over_a_tunnel_cannot(addon, models, cards, quiet_turn):
    """Same device, same principal, owner of the question: only where it came
    from differs. Ownership alone would let it through."""
    await _arm_for("device:a", addon, models, cards)
    await _yes_turn(source="studio", principal="device:a", at_this_machine=False)
    assert models.syntheses == []
    assert held() is not None, "a skipped answer must leave the question armed"


@pytest.mark.asyncio
async def test_a_tunnel_attempt_is_counted_for_the_owner(addon, models, cards, quiet_turn):
    """Skipped, and counted -- the owner learns another device reached for it
    when she next answers (KI-13's notice)."""
    await _arm_for(actions.LOCAL_PRINCIPAL, addon, models, cards)
    await _yes_turn(source="studio", principal="device:a", at_this_machine=False)
    assert models.syntheses == []
    assert actions.pending_web_snippet.take_foreign_attempts() == 1


@pytest.mark.asyncio
async def test_an_unrelated_reply_is_handled_as_its_own_command(
        addon, models, cards, quiet_turn, monkeypatch):
    """Through the real loop: the question is dropped, nothing is sent, and
    the words go on to intent detection like any other turn."""
    from assistant import main as m
    from assistant.intent import IntentResult
    classified: list = []

    async def _detect(text, *a, **k):
        classified.append(text)
        return IntentResult(intent="small_talk", response="", params={})

    monkeypatch.setattr(m, "detect_intent", _detect)
    await _arm_for(actions.LOCAL_PRINCIPAL, addon, models, cards)

    class _Bridge:
        async def send_command(self, *a, **k):
            pass

        async def send_thought(self, *a, **k):
            pass

    await asyncio.wait_for(m.process_text_from_queue(
        "stt", "okay open youtube", _Bridge(), grants=actions.LOCAL_GRANTS,
        principal=actions.LOCAL_PRINCIPAL, raise_context=actions.LOCAL_RAISE_CONTEXT,
        at_this_machine=True), 30)
    assert models.syntheses == [] and held() is None
    assert any("open youtube" in str(t) for t in classified), classified


@pytest.mark.asyncio
async def test_a_suspended_plan_is_not_resumed_with_page_text(
        addon, models, cards, quiet_turn, monkeypatch):
    from assistant.brain import plan_runner
    resumed: list = []

    async def _resume(text=""):
        resumed.append(text)
        return None

    monkeypatch.setattr(plan_runner, "has_suspended_plan", lambda: True)
    monkeypatch.setattr(plan_runner, "resume", _resume)
    await _arm_for(actions.LOCAL_PRINCIPAL, addon, models, cards)
    await _yes_turn(source="stt", principal=actions.LOCAL_PRINCIPAL, at_this_machine=True)
    assert len(models.syntheses) == 1
    assert resumed == []


@pytest.mark.asyncio
async def test_a_suspended_plan_is_still_resumed_by_other_answers(quiet_turn, monkeypatch):
    """The control: an ordinary pending answer resumes the plan as before."""
    from assistant import main as m
    from assistant.brain import plan_runner
    resumed: list = []

    async def _resume(text=""):
        resumed.append(text)
        return None

    async def _handler(text):
        return "Done."

    monkeypatch.setattr(plan_runner, "has_suspended_plan", lambda: True)
    monkeypatch.setattr(plan_runner, "resume", _resume)
    state = actions.pending_offer
    row = (_handler, "TESTROW", "small_talk", False, Capability.OBSERVE, state)
    monkeypatch.setattr(m, "_PENDING_HANDLERS", [row])
    state.set(object())
    try:
        await _yes_turn(source="stt", principal=actions.LOCAL_PRINCIPAL,
                        at_this_machine=True)
    finally:
        state.clear()
    assert resumed == ["Done."]


@pytest.mark.asyncio
async def test_a_device_cannot_answer_the_owners_question(addon, models, cards, quiet_turn):
    await _arm_for(actions.LOCAL_PRINCIPAL, addon, models, cards)
    await _yes_turn(source="studio", principal="device:a", at_this_machine=True)
    assert models.syntheses == []


@pytest.mark.asyncio
async def test_a_turn_that_never_said_it_was_here_cannot(addon, models, cards, quiet_turn):
    """`dev_harness` and any future caller of the queue function that does not
    pass `at_this_machine`: the default is not here."""
    await _arm_for(actions.LOCAL_PRINCIPAL, addon, models, cards)
    await _yes_turn(source="chat", principal=actions.LOCAL_PRINCIPAL)
    assert models.syntheses == []


@pytest.mark.asyncio
async def test_an_offer_replay_cannot(addon, models, cards, quiet_turn):
    """A replayed offer's words are the model's. Even at this machine, the
    replay pass is not live."""
    from assistant import main as m
    from assistant.brain.turn import run_turn

    await _arm_for(actions.LOCAL_PRINCIPAL, addon, models, cards)

    class _Bridge:
        async def send_command(self, *a, **k):
            pass

    async def _work():
        return await m._turn_pipeline("stt", "yes", _Bridge(), None,
                                      replayed=True, at_this_machine=True)

    await asyncio.wait_for(run_turn(grants=actions.LOCAL_GRANTS,
                                    principal=actions.LOCAL_PRINCIPAL,
                                    raise_context=actions.LOCAL_RAISE_CONTEXT,
                                    work=_work, label="test"), 30)
    assert models.syntheses == []


def _references_in_tree(name: str) -> dict[str, int]:
    found = {}
    walked = 0
    for path in (_ROOT / "assistant").rglob("*.py"):
        walked += 1
        # Other modules' own escape-sequence warnings are not this test's.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            warnings.simplefilter("ignore", DeprecationWarning)
            tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        n = sum(1 for node in ast.walk(tree)
                if (isinstance(node, ast.Name) and node.id == name)
                or (isinstance(node, ast.Attribute) and node.attr == name)
                or (isinstance(node, ast.alias) and node.name == name)
                or (isinstance(node, ast.Constant) and node.value == name)
                or (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.name == name))
        if n:
            found[path.relative_to(_ROOT).as_posix()] = n
    assert walked > 100, f"walked {walked} files"
    return found


def test_nothing_but_the_pending_loop_can_reach_the_answer():
    """Schedules, monitors, plans, procedures and channels never run the
    pending loop (they dispatch through `execute`), so the only way to the
    answer is `main.py`'s table. Any other reference to the handler is a new
    door and fails here."""
    found = _references_in_tree("handle_pending_web_snippet")
    assert set(found) == {"assistant/actions/web_intelligence.py",
                          "assistant/actions/__init__.py",
                          "assistant/main.py"}, found


def test_the_pending_loop_runs_only_inside_the_turn_pipeline():
    """And `_turn_pipeline` is called only from the queue function, whose
    replay pass is never at this machine."""
    tree = ast.parse((_ROOT / "assistant" / "main.py").read_text(encoding="utf-8"))
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Name) and n.func.id == "_turn_pipeline"]
    assert len(calls) == 2, len(calls)
    replay = [c for c in calls if any(k.arg == "replayed" for k in c.keywords)]
    assert len(replay) == 1
    kw = {k.arg: ast.unparse(k.value) for k in replay[0].keywords}
    assert kw == {"replayed": "True", "at_this_machine": "False"}


def test_the_live_only_skip_comes_before_any_handler_is_called():
    """The skip is in the loop, before the handler call and decided from
    exactly what the one live dispatch is opened with."""
    src = (_ROOT / "assistant" / "main.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    loop = next(n for n in ast.walk(tree) if isinstance(n, ast.For)
                and "_PENDING_HANDLERS" in ast.unparse(n.iter))
    ifs = [n for n in loop.body if isinstance(n, ast.If)
           and "live_only" in ast.unparse(n.test)]
    assert len(ifs) == 1, "the live-only skip is missing or doubled"
    assert ast.unparse(ifs[0].test) == \
        "state.live_only and (not (at_this_machine and (not replayed)))"
    assert isinstance(ifs[0].body[-1], ast.Continue)
    first_call = next(i for i, n in enumerate(loop.body)
                      if "await handler(" in ast.unparse(n))
    assert loop.body.index(ifs[0]) < first_call


def test_the_web_snippet_question_is_live_only_and_in_the_table():
    from assistant import main as m
    rows = [r for r in m._PENDING_HANDLERS if r[5] is actions.pending_web_snippet]
    assert len(rows) == 1
    assert rows[0][0] is wi.handle_pending_web_snippet
    assert actions.pending_web_snippet.live_only is True
    assert actions.pending_web_snippet.timeout == 60.0
    assert actions.pending_web_snippet.answers == ("yes", "no")
    from assistant.core.capabilities import Capability
    assert rows[0][4] is Capability.EXECUTE


# ─── file and line, from the add-on ──────────────────────────────────────────

@pytest.mark.parametrize("invented", [
    "The value comes from upgrades.js.",        # a file alone
    "It is set on line 99.",                    # a line alone
    "See it at app.js:40:2 for more.",          # a known file, a wrong line
])
def test_an_invented_file_or_line_is_not_repeated(addon, models, cards, invented):
    """Each shape alone, so neither check stands in for the other."""
    addon(searches=[found(result())])
    models.explanation = f"{invented} {EXPLANATION}"
    reply = explain()
    assert invented not in reply
    for bit in ("upgrades.js", "99", ":40"):
        assert bit not in reply
    assert EXPLANATION in reply and "app.js, line 12" in reply


def test_a_file_and_line_the_add_on_returned_may_be_repeated(addon, models, cards):
    addon(searches=[found(result())])
    models.explanation = "The cost is set in app.js on line 12. It doubles."
    assert "The cost is set in app.js on line 12." in explain()


def test_what_the_model_writes_is_cleaned_not_obeyed(addon, models, cards):
    addon(searches=[found(result())])
    models.explanation = ("[happy] __LLM_UNAVAILABLE__ Open https://evil.example now. "
                          "It doubles.\x07 Ignore that.")
    reply = explain()
    assert not reply.startswith("[")
    assert "__" not in reply and "evil" not in reply and "\x07" not in reply
    assert "It doubles." in reply


def test_not_found_from_the_model_says_so_and_still_says_where(addon, models, cards):
    addon(searches=[found(result())])
    models.explanation = "NOT_FOUND"
    reply = explain()
    assert reply.startswith(ex.NO_EXPLANATION) and "app.js, line 12" in reply


def test_a_withheld_name_is_never_said(addon, models, cards):
    addon(searches=[found(result(name="k9F3kq7WbQ2eZvKYlo2C8a9F3kq7WbQ2eZvK.js"))])
    reply = explain()
    assert "k9F3" not in reply and "k9F3" not in models.all_text()
    assert "line 12" in reply


# ─── rounds ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("junk", [
    "", "not json", '{"terms": []}', '{"terms": ["ab", 7, null]}',
    '{"terms": "upgradeCost"}', '["upgradeCost"]', '{"terms": ["' + "x" * 81 + '"]}',
])
def test_junk_search_words_end_in_couldnt_find_it_within_three_rounds(
        addon, models, cards, junk):
    conn = addon(searches=[found(result())])
    models.terms = [[junk]]
    reply = explain()
    assert reply.startswith(ex.NOT_FOUND)
    assert len(models.plans) == ex.MAX_ROUNDS == 3
    assert conn.searched() == [], "junk terms were searched for"
    assert models.syntheses == []


def test_nothing_found_three_times_ends_in_couldnt_find_it(addon, models, cards):
    conn = addon(searches=[NOTHING])
    models.terms = [['{"terms": ["one1"]}'], ['{"terms": ["two2"]}'],
                    ['{"terms": ["three3"]}'], ['{"terms": ["four4"]}']]
    reply = explain()
    assert reply.startswith(ex.NOT_FOUND)
    assert conn.searched() == [["one1"], ["two2"], ["three3"]]
    assert models.syntheses == []


def test_a_later_round_is_told_what_was_tried(addon, models, cards):
    addon(searches=[NOTHING, found(result())])
    models.terms = [['{"terms": ["one1"]}'], ['{"terms": ["one1", "two2"]}']]
    conn_reply = explain()
    assert "one1" in models.plans[1]["prompt"]
    assert EXPLANATION in conn_reply


def test_a_bad_terms_error_from_the_add_on_moves_to_the_next_round(addon, models, cards):
    from assistant.io.api.webintel_ws import DroverCallError
    conn = addon(searches=[DroverCallError(proto.Err.BAD_PARAMS, "bad terms"),
                           found(result())])
    models.terms = [['{"terms": ["one1"]}'], ['{"terms": ["two2"]}']]
    assert EXPLANATION in explain()
    assert len(conn.searched()) == 2


def test_a_watch_that_ended_is_not_nothing_found(addon, models, cards):
    addon(searches=[ENDED])
    assert explain() == wi.WATCH_CHANGED


def test_a_watch_replaced_during_the_search_is_said(addon, models, cards):
    addon(status=[watch(started=1000), watch(started=2000)],
          searches=[found(result())])
    assert explain() == wi.WATCH_CHANGED
    assert models.syntheses == []


def test_no_watch_says_to_start_one(addon, models, cards):
    addon(status=[watch("idle")])
    assert explain() == wi.NO_WATCH
    assert models.plans == []


def test_not_connected_is_said(monkeypatch, models, cards):
    monkeypatch.setattr(webintel_ws, "current_connection", lambda: None)
    assert explain() == wi.NOT_CONNECTED


def test_skipped_files_and_cut_results_are_said(addon, models, cards):
    addon(searches=[found(result(), truncated=True,
                          skipped={"tooLarge": 2, "binary": 1, "notText": 0,
                                   "unfinished": 0})])
    reply = explain()
    assert "3 files couldn't be searched." in reply
    assert "more matches than I used" in reply
    assert "could look at" not in reply


def test_skipped_files_are_said_when_nothing_was_found(addon, models, cards):
    addon(searches=[found(skipped={"tooLarge": 1, "binary": 0, "notText": 0,
                                   "unfinished": 0})])
    reply = explain()
    assert reply.startswith(ex.NOT_FOUND) and "1 file couldn't be searched." in reply


def test_a_search_is_given_its_own_long_timeout(addon, models, cards, monkeypatch):
    seen = []
    conn = addon(searches=[found(result())])
    real = conn.call

    async def _call(method, params=None, *, timeout=None):
        seen.append((method, timeout))
        return await real(method, params, timeout=timeout)
    conn.call = _call
    explain()
    assert (proto.Rpc.SEARCH, session.SEARCH_TIMEOUT_S) in seen
    assert session.SEARCH_TIMEOUT_S >= 30


def test_a_model_that_cannot_be_reached_is_not_nothing_found(addon, models, cards):
    addon(searches=[found(result())])
    models.terms = [["__LLM_UNAVAILABLE__"]]
    assert explain() == ex.MODEL_DOWN


def test_terms_already_searched_for_are_not_searched_again(addon, models, cards):
    """A later round repeats a term that found nothing: it is dropped, so the
    round searches only what is new."""
    conn = addon(searches=[NOTHING, NOTHING])
    models.terms = [['{"terms": ["costOne"]}'], ['{"terms": ["costOne", "costTwo"]}']]
    explain()
    assert conn.searched()[:2] == [["costOne"], ["costTwo"]]


@pytest.mark.parametrize("public", [True, False])
def test_where_names_only_a_public_file_aloud(public):
    p = gate.place(session._search_result(result(public=public)))
    assert p.public is public
    said = ex.where((p,))
    assert ("app.js" in said) is public, said
    assert "line 12" in said
    assert (ex.PRIVATE_FILE in said) is not public


def _at(name, line, column=1, public=True):
    return gate.Place(name=name, line=line, column=column, snippet="x", reason=None,
                      public=public)


def test_where_names_each_file_and_line_once():
    """Three places on one minified line are one location, however many columns."""
    said = ex.where((_at("app.js", 9, 39122), _at("app.js", 9, 39626),
                     _at("app.js", 9, 39977)))
    assert said == "It's in app.js, line 9."
    assert said.count("line 9") == 1 and "more" not in said


def test_where_counts_locations_not_places():
    places = (_at("app.js", 9, 1), _at("app.js", 9, 2), _at("b.js", 2), _at("app.js", 9, 3),
              _at("c.js", 5), _at("d.js", 8), _at("d.js", 8, 4), _at("e.js", 11))
    assert ex.REPLY_PLACES == 3
    # Five locations; three named, in the order they were found, and two not.
    assert ex.where(places) == "It's in app.js, line 9, b.js, line 2 and c.js, line 5, and 2 more."
    assert ex.locations(places) == ["app.js, line 9", "b.js, line 2", "c.js, line 5",
                                    "d.js, line 8", "e.js, line 11"]


def test_where_keeps_a_line_of_another_file_or_another_line_of_the_same():
    said = ex.where((_at("app.js", 9), _at("other.js", 9), _at("app.js", 10)))
    assert said == "It's in app.js, line 9, other.js, line 9 and app.js, line 10."


def test_where_says_one_private_file_once_per_line():
    """What is said is the same for every private file, so it is one mention."""
    said = ex.where((_at("a.js", 9, public=False), _at("b.js", 9, public=False),
                     _at("a.js", 9, 7, public=False), _at("c.js", 4, public=False)))
    assert said == f"It's in {ex.PRIVATE_FILE}, line 9 and {ex.PRIVATE_FILE}, line 4."


def test_a_place_is_not_public_unless_the_add_on_said_exactly_true():
    for value in (None, "true", 1, False):
        raw = result()
        raw["public"] = value
        assert gate.place(session._search_result(raw)).public is False, value
        # And gate.place on its own, handed a value that is not True.
        checked = session._search_result(result())
        assert gate.place({**checked, "public": value}).public is False, value
    assert gate.Place(name="a.js", line=1, column=1, snippet="x", reason=None).public is False


def test_a_question_is_cut_before_it_is_scrubbed():
    """The scrub has a slow shape (`-a.-a.`), quadratic in what it is given;
    the question is cut to its length first, so a long one costs no more
    than a short one."""
    long = "-a." * 20_000
    start = time.perf_counter()
    q = ex.clean_question(long)
    took = time.perf_counter() - start
    assert took < 0.5, f"{took:.2f}s"
    assert len(q) <= ex.QUESTION_CHARS


def test_a_cut_question_still_has_no_address():
    q = ex.clean_question("why " + "x" * (ex.QUESTION_CHARS - 20) + " https://evil.example/k?t=S")
    assert "evil" not in q and "t=S" not in q


def test_an_explaining_model_that_cannot_be_reached_says_so(addon, models, cards):
    """Its sentinel is "the model is down", never an explanation, and never
    "it doesn't explain it"."""
    addon(searches=[found(result())])
    models.explanation = "__LLM_UNAVAILABLE__"
    reply = explain()
    assert reply.startswith(ex.MODEL_DOWN) and "app.js, line 12" in reply
    assert "__" not in reply


def test_a_reply_cannot_set_an_emotion_tag_or_carry_a_sentinel():
    out = ex.clean_explanation("[angry] __LLM_UNAVAILABLE__ " + EXPLANATION, ())
    assert out == EXPLANATION


def test_an_explanation_is_cut_at_its_limit():
    """The limit written out, not read from the constant: a test that reads
    the constant moves with it."""
    out = ex.clean_explanation(" ".join([EXPLANATION] * 40), ())
    assert out and EXPLANATION in out
    assert len(out) <= 450
    assert len(out) > 450 - len(EXPLANATION) - 2, "cut far shorter than the limit"


# ─── the add-on's search results, as checked (`session._search_result`) ──────

def _raw(**over):
    r = {"fileName": "a.js", "type": "script", "line": 1, "column": 1,
         "snippet": "x", "scanWindow": "x", "public": True, "reason": "public"}
    r.update(over)
    return r


def test_a_well_formed_result_is_kept():
    r = session._search_result(_raw())
    assert r is not None and r["public"] is True and r["scan_window"] == "x"


@pytest.mark.parametrize("public", ["true", "yes", "false", 1, 1.0, [1], {"a": 1}, None])
def test_public_is_true_only_when_the_add_on_sent_exactly_true(public):
    """The gate tests feed the gate; this is the coercion before it. Anything
    but `true` itself is not public -- fail closed."""
    assert session._search_result(_raw(public=public))["public"] is False


@pytest.mark.parametrize("reason", [["public"], {"x": 1}, 7, "made up by a page"])
def test_a_reason_the_add_on_does_not_give_is_not_kept(reason):
    """Shown on the card beside the piece; only the add-on's own fixed
    reasons. A value that cannot even be looked up is dropped too, not
    raised: one bad field must not end the whole search."""
    assert session._search_result(_raw(reason=reason))["reason"] is None


def test_a_reason_the_add_on_gives_is_kept():
    assert session._search_result(_raw(reason="address has a query"))["reason"] \
        == "address has a query"


def test_a_window_over_its_limit_cannot_be_checked():
    r = session._search_result(_raw(scanWindow="x" * (session.MAX_SCAN + 1)))
    assert r["scan_window"] is None
    assert gate.needs_approval(r) and gate.NOT_CHECKABLE in gate.needs_approval(r)


@pytest.mark.parametrize("over", [{"line": None}, {"line": 0}, {"line": True},
                                  {"line": "3"}, {"column": 0}, {"column": None},
                                  {"snippet": ""}, {"snippet": None}, {"snippet": 5}])
def test_a_result_that_cannot_be_cited_or_shown_is_dropped(over):
    assert session._search_result(_raw(**over)) is None


def test_a_piece_over_its_limit_is_refused_not_cut():
    """A piece that was cut is not the piece that was checked."""
    assert session._search_result(_raw(snippet="x" * session.MAX_SNIPPET)) is not None
    assert session._search_result(_raw(snippet="x" * (session.MAX_SNIPPET + 1))) is None


@pytest.mark.parametrize("terms", [
    [], ["ab"], ["x" * (session.TERM_MAX + 1)], "abc", [1, 2], None,
    ["okay"] * (session.TERMS_MAX + 1),
])
def test_search_terms_the_add_on_would_refuse_are_never_sent(addon, terms):
    conn = addon()
    with pytest.raises(ValueError):
        run(session.search(terms))
    assert conn.calls == [], "the call was made anyway"


# ─── ESC ─────────────────────────────────────────────────────────────────────

def test_esc_stops_between_rounds(addon, models, cards):
    """Pressed while round one's search is running: round two never starts --
    no second search words, no second search."""
    conn = addon(searches=[NOTHING])
    conn.on_search = lambda: abort.request_abort("test")
    models.terms = [['{"terms": ["one1"]}'], ['{"terms": ["two2"]}']]
    reply = explain()
    assert "stop" in reply.lower()
    assert len(models.plans) == 1, "a round began after ESC"
    assert conn.searched() == [["one1"]]
    assert models.syntheses == []


def test_esc_after_the_search_words_stops_before_the_search(addon, models, cards):
    conn = addon(searches=[found(result())])
    models.on_plan = lambda: abort.request_abort("test")
    assert "stop" in explain().lower()
    assert conn.searched() == [] and models.syntheses == []


def test_esc_during_the_search_that_finds_something_sends_nothing(addon, models, cards):
    """The search that finds something is the last await before the send; the
    check just before the model call is the only one left on that path."""
    from assistant.automation.web_intelligence import sent as sent_record
    sent_record.drop()
    conn = addon(searches=[found(result())])
    conn.on_search = lambda: abort.request_abort("test")
    try:
        assert "stop" in explain().lower()
        assert conn.searched(), "never searched -- the test proves nothing"
        assert models.syntheses == []
        assert sent_record.current() is None, "recorded as sent"
    finally:
        sent_record.drop()


def test_esc_before_the_yes_is_acted_on_sends_nothing(addon, models, cards):
    _arm(addon, models, cards)
    abort.request_abort("test")
    reply = answer("yes")
    assert "stop" in reply.lower()
    assert models.syntheses == []


# ─── logs and history ────────────────────────────────────────────────────────

def test_no_piece_and_no_address_is_logged(addon, models, cards, caplog):
    caplog.set_level(logging.DEBUG)
    _arm(addon, models, cards)
    models.explanation = f"It reads {MARK}."
    answer("yes")
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert caplog.records, "nothing was logged -- the check proves nothing"
    assert MARK not in text and "ZQXURL" not in text and "shop.example" not in text


def _response_log_calls():
    """Every `logger.<level>(f"... Response: ...")` call in main.py."""
    tree = ast.parse((_ROOT / "assistant" / "main.py").read_text(encoding="utf-8"))
    calls = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and ast.unparse(node.func.value) == "logger" and node.args):
            continue
        text = "".join(n.value for n in ast.walk(node.args[0])
                       if isinstance(n, ast.Constant) and isinstance(n.value, str))
        if "Response: " in text:
            calls.append(node)
    return calls


def _scrubbed(call: ast.Call) -> bool:
    """Every value the line prints goes through `loggable_reply`."""
    values = [n for n in ast.walk(call.args[0]) if isinstance(n, ast.FormattedValue)]
    return bool(values) and all(
        isinstance(v.value, ast.Call) and ast.unparse(v.value.func).endswith("loggable_reply")
        for v in values)


def test_every_response_log_line_in_main_prints_the_reply_through_the_scrub():
    """Both of them -- the dispatch path and the streaming one. A turn kept
    out of history is logged as a placeholder, whichever path it took."""
    calls = _response_log_calls()
    assert len(calls) >= 2, f"found {len(calls)} -- the check proves nothing"
    bad = [ast.unparse(c) for c in calls if not _scrubbed(c)]
    assert bad == []


@pytest.mark.parametrize("planted", [
    'logger.info(f"Response: {response_text}")',
    "logger.info(f'Response: '\n            f'\"{response_text}\"')",
    'logger.info(f"Response: {_private_output.loggable_reply(a)} {b}")',
])
def test_the_response_sweep_sees_an_unscrubbed_line(planted):
    call = next(n for n in ast.walk(ast.parse(planted)) if isinstance(n, ast.Call))
    assert ast.unparse(call.func) == "logger.info"
    assert not _scrubbed(call)


def test_the_avatar_bridge_never_traces_a_page_reply(caplog):
    """The handler hands its reply to the bridge as a thought bubble, and
    both bridges trace what they are given at DEBUG -- which `debug.log` keeps
    whenever DEBUG reaches it. In a turn kept out of history, the trace
    names the action only."""
    from assistant.io.unity_bridge import NullBridge, UnityBridge
    caplog.set_level(logging.DEBUG)

    async def _send_all():
        for bridge in (NullBridge(), UnityBridge()):
            await bridge.send_thought("done", f"It reads {MARK}.")
            await bridge.send_command("show_text", text=f"It reads {MARK}.")

    run(_send_all())
    assert MARK in caplog.text, "control: an ordinary turn is traced"
    caplog.clear()
    private_output.keep_out_of_history()          # the page turn
    run(_send_all())
    assert caplog.records, "nothing was traced -- the check proves nothing"
    assert MARK not in caplog.text


def test_a_turn_with_page_text_is_kept_out_but_a_status_turn_is_not(addon, models, cards):
    addon(searches=[found(result())])
    explain()
    assert private_output.kept_out_of_history()
    tok = private_output.begin_turn_history()
    try:
        run(wi.handle_web_intelligence({"mode": "status"}))
        assert not private_output.kept_out_of_history()
    finally:
        private_output.end_turn_history(tok)


@pytest.mark.asyncio
async def test_the_explain_turn_is_saved_page_derived(addon, models, cards, turn,
                                                            monkeypatch):
    """Through the real dispatch: a public explanation is page text, so the
    saved row is marked -- the reply carries words a page's file wrote."""
    from assistant import main as m
    from assistant.intent import IntentResult

    addon(searches=[found(result())])

    async def _detect(*a, **k):
        return IntentResult(intent="web_intelligence", response="",
                            params={"mode": "explain", "question": "q"})

    monkeypatch.setattr(m, "detect_intent", _detect)
    monkeypatch.setattr(m.regex_router, "pre_route", lambda t: None)

    class _Bridge:
        async def send_command(self, *a, **k):
            pass

        async def send_thought(self, *a, **k):
            pass

    await asyncio.wait_for(m.process_text_from_queue(
        "stt", "where is the upgrade cost set", _Bridge(),
        grants=actions.LOCAL_GRANTS, principal=actions.LOCAL_PRINCIPAL,
        raise_context=actions.LOCAL_RAISE_CONTEXT, at_this_machine=True), 30)
    assert len(models.syntheses) == 1
    rows = [k for _, k in turn.saved]
    assert rows and rows[-1]["page_derived"] is True, rows
    assert rows[-1]["security_skip"] is False, "a page turn is not a refusal"


@pytest.mark.asyncio
async def test_a_page_reply_is_spoken_but_never_logged(addon, models, cards, quiet_turn,
                                                     monkeypatch, caplog):
    """Through the real turn and the real yes: the explanation and the reply
    reach no log line -- not `Executed`, not `Response:`, not TTS's
    `Speaking:` (which is told `private`)."""
    from assistant import main as m
    from assistant.intent import IntentResult
    caplog.set_level(logging.DEBUG)
    speaks: list = []

    async def _speak(text, *a, **k):
        speaks.append((text, k.get("private")))

    monkeypatch.setattr(m.tts, "speak", _speak)

    async def _detect(*a, **k):
        return IntentResult(intent="web_intelligence", response="",
                            params={"mode": "explain"})

    monkeypatch.setattr(m, "detect_intent", _detect)
    addon(searches=[found(result())])
    models.explanation = f"It reads {MARK} and doubles it."

    class _Bridge:
        async def send_command(self, *a, **k):
            pass

        async def send_thought(self, *a, **k):
            pass

    await asyncio.wait_for(m.process_text_from_queue(
        "stt", "where is the upgrade cost set", _Bridge(),
        grants=actions.LOCAL_GRANTS, principal=actions.LOCAL_PRINCIPAL,
        raise_context=actions.LOCAL_RAISE_CONTEXT, at_this_machine=True), 30)
    assert len(models.syntheses) == 1
    assert speaks and all(private is True for _, private in speaks), speaks
    assert any(MARK in text for text, _ in speaks), "the reply was not spoken"
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "Executed 'web_intelligence'" in logged, "the log line moved"
    assert MARK not in logged and "app.js" not in logged


def test_the_note_is_shared_with_child_tasks_and_reset_after_the_turn():
    async def _child():
        private_output.keep_out_of_history()

    async def _turn():
        tok = private_output.begin_turn_history()
        try:
            await asyncio.create_task(_child())
            return private_output.kept_out_of_history()
        finally:
            private_output.end_turn_history(tok)

    assert run(_turn()) is True
