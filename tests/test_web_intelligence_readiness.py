"""Web Intelligence, made ready to use (Task 10b). Pinned here:

  - the add-on's fifth skipped kind, `watchFull` (bodies left out because the
    watch's own total ran out), is read and said as that;
  - a yes with a question mark ("Yes?") is not consent: nothing is sent;
  - "show me what you sent": the last explanation's pieces, exactly as the
    model got them, go on a private card -- held in memory only, dropped by
    "forget", Stop, a watch that ended or was replaced, a time limit, and a
    restart (nothing is written); never in the reply or a log; live turns at
    this machine only;
  - "set up web intelligence" while the Studio daemon is off, or on but not
    serving the add-on's socket, says so with the steps;
  - the Studio transcript shows page-derived turns only to the person at this
    machine (the loopback `local` listener). Every other caller -- and any
    caller that does not say -- gets the transcript without them.

No model, no network, no desktop. The add-on and both model contracts are
faked (`tests/test_web_intelligence_explain.py`'s fixtures, imported).

Run with:  py -3.11 -m pytest tests/test_web_intelligence_readiness.py -v
"""
from __future__ import annotations

import ast
import asyncio
import logging
import pathlib
import sys
import time

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import assistant.actions as actions  # noqa: E402
from assistant.actions import web_intelligence as wi  # noqa: E402
from assistant.automation.web_intelligence import explain as ex  # noqa: E402
from assistant.automation.web_intelligence import gate, sent, session  # noqa: E402
from assistant.core import private_output  # noqa: E402
from assistant.core.principal import live_dispatch  # noqa: E402

# The explain file's fakes: the add-on, both model contracts, the private
# cards, and the singletons reset around every test (autouse).
from tests.test_web_intelligence_explain import (  # noqa: E402,F401
    EXPLANATION, MARK, PAGE_URL, _arm, addon, answer, cards, clean_state, explain, found,
    held, models, result, run, watch,
)


@pytest.fixture(autouse=True)
def nothing_sent_before_or_after():
    sent.drop()
    yield
    sent.drop()


def ask(mode, **params):
    return run(wi.handle_web_intelligence({"mode": mode, **params}))


# ─── watchFull ───────────────────────────────────────────────────────────────

def _skipped(**over):
    s = {"tooLarge": 0, "watchFull": 0, "binary": 0, "notText": 0, "unfinished": 0}
    s.update(over)
    return s


def test_the_watch_full_count_is_read():
    reply = session._search_reply({"watching": True, "results": [],
                                   "truncated": False,
                                   "skipped": _skipped(watchFull=4, binary=1)})
    assert reply.skipped["watchFull"] == 4
    assert reply.not_searched == 5


def test_files_left_out_because_the_watch_was_full_are_said_as_that(addon, models, cards):
    addon(searches=[found(result(), skipped=_skipped(watchFull=2))])
    reply = explain()
    assert ex.WATCH_FULL.format(n=2, s="s") in reply, reply
    assert "couldn't be searched" not in reply, "said as some other reason"


def test_watch_full_and_other_skips_are_counted_apart(addon, models, cards):
    addon(searches=[found(skipped=_skipped(watchFull=1, tooLarge=2))])
    reply = explain()
    assert reply.startswith(ex.NOT_FOUND)
    assert ex.WATCH_FULL.format(n=1, s="") in reply
    assert "2 files couldn't be searched." in reply


# ─── "Yes?" ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text", ["Yes?", "yes?", "Okay?", "go ahead?", "yes ?",
                                  "Sure??", "yes\uff1f", "\u00bfyes?", "No?"])
def test_an_answer_asked_as_a_question_sends_nothing(addon, models, cards, text):
    _arm(addon, models, cards)
    reply = answer(text)
    assert models.syntheses == [], f"{text!r} was taken as consent"
    assert reply == wi.ASKED_NOT_ANSWERED
    assert held() is None and not cards.is_open(wi.SNIPPETS_CARD)


@pytest.mark.parametrize("text", ["Yes.", "yes!", "Yes, please."])
def test_a_yes_without_a_question_mark_is_still_consent(addon, models, cards, text):
    _arm(addon, models, cards)
    answer(text)
    assert len(models.syntheses) == 1


# ─── what was sent: the record ───────────────────────────────────────────────

def _sent_card(cards):
    shown = cards.shown(wi.SENT_CARD)
    assert shown, "no card of what was sent"
    return shown[-1]


def test_show_me_what_you_sent_after_a_public_explanation(addon, models, cards):
    addon(searches=[found(result())])
    explain()
    assert len(models.syntheses) == 1
    prompt = models.syntheses[0]["prompt"]
    reply = ask("sent")
    assert reply == wi.SENT_SHOWN
    body = _sent_card(cards)
    place = gate.place(session._search_result(result()))
    # Exactly what the model got: the piece as sent, and the question.
    assert gate.for_model(place) in prompt and gate.for_model(place) in body
    assert "where is the upgrade cost set" in body
    assert wi.SENT_PUBLIC in body
    assert MARK not in reply and "app.js" not in reply


def test_a_piece_sent_after_a_yes_says_it_needed_one(addon, models, cards):
    _arm(addon, models, cards)
    answer("yes")
    ask("sent")
    body = _sent_card(cards)
    assert MARK in body and gate.NOT_PUBLIC in body
    assert wi.SENT_PUBLIC not in body


def test_what_was_not_sent_is_not_shown_as_sent(addon, models, cards):
    _arm(addon, models, cards)
    answer("no")
    assert ask("sent") == wi.NOTHING_SENT
    assert cards.shown(wi.SENT_CARD) == []


def test_a_send_whose_model_failed_is_still_recorded(addon, models, cards):
    """The pieces left the PC before the model failed."""
    addon(searches=[found(result())])
    models.explanation = RuntimeError("provider down")
    assert explain().startswith(ex.MODEL_DOWN)
    ask("sent")
    assert MARK in _sent_card(cards)


def test_a_newer_explanation_replaces_the_record(addon, models, cards):
    addon(searches=[found(result())])
    explain()
    addon(searches=[found(result(snippet="function other() { return ZQXSECOND; }",
                                 name="b.js"))])
    explain("why is the second thing")
    ask("sent")
    body = _sent_card(cards)
    assert "ZQXSECOND" in body and MARK not in body


def test_forget_drops_it_and_closes_the_card(addon, models, cards):
    addon(searches=[found(result())])
    explain()
    ask("sent")
    assert ask("forget_sent") == wi.SENT_FORGOTTEN
    assert wi.SENT_CARD in cards.closed
    assert sent.current() is None
    assert ask("sent") == wi.NOTHING_SENT
    assert ask("forget_sent") == wi.NOTHING_TO_FORGET


def test_stop_drops_it(addon, models, cards):
    addon(searches=[found(result())])
    explain()
    ask("stop")
    assert sent.current() is None
    assert ask("sent") == wi.NOTHING_SENT


def test_stop_drops_it_even_when_the_add_on_is_gone(addon, models, cards, monkeypatch):
    from assistant.io.api import webintel_ws
    addon(searches=[found(result())])
    explain()
    monkeypatch.setattr(webintel_ws, "current_connection", lambda: None)
    assert ask("stop") == wi.NOT_CONNECTED
    assert sent.current() is None


@pytest.mark.parametrize("now", [watch("idle"), watch(started=2000)],
                         ids=["ended", "replaced"])
def test_a_watch_that_ended_or_was_replaced_drops_it(addon, models, cards, now):
    conn = addon(searches=[found(result())])
    explain()
    assert sent.current() is not None
    conn.status = [now]
    assert ask("sent") == wi.NOTHING_SENT
    assert sent.current() is None and wi.SENT_CARD in cards.closed


def test_a_watch_that_stopped_recording_but_still_holds_its_data_keeps_it(
        addon, models, cards):
    """The add-on's `held` state: the same watch, still holding what it
    recorded. The record stays until that watch is dropped (documented)."""
    conn = addon(searches=[found(result())])
    explain()
    conn.status = [watch("held")]
    assert ask("sent") == wi.SENT_SHOWN


def test_a_changed_watch_is_seen_only_when_tenka_next_asks(addon, models, cards):
    """The add-on pushes nothing: a new watch drops the record when TENKA next
    hears about the watch, not before (documented)."""
    conn = addon(searches=[found(result())])
    explain()
    conn.status = [watch(started=2000)]
    assert sent.current() is not None, "dropped without asking -- update the docs"
    run(session.watch_state())
    assert sent.current() is None


def test_any_look_at_the_watch_drops_it_once_the_watch_changed(addon, models, cards):
    """Not only the "sent" question: a status question sees the new watch too."""
    conn = addon(searches=[found(result())])
    explain()
    conn.status = [watch(started=3000)]
    ask("status")
    assert sent.current() is None


def test_it_lapses_after_the_time_limit(addon, models, cards, monkeypatch):
    addon(searches=[found(result())])
    explain()
    now = time.monotonic()
    monkeypatch.setattr(sent, "_now", lambda: now + sent.TTL_S + 1)
    assert sent.current() is None
    assert ask("sent") == wi.NOTHING_SENT


def test_the_time_limit_clears_memory_without_being_asked(addon, models, cards,
                                                          monkeypatch):
    """Not only refused on the next look: the text itself is let go, and the
    card closed, when the time is up."""
    monkeypatch.setattr(sent, "TTL_S", 0.05)
    addon(searches=[found(result())])
    explain()
    ask("sent")
    deadline = time.monotonic() + 3
    while sent._record is not None and time.monotonic() < deadline:
        time.sleep(0.02)
    assert sent._record is None, "the text outlived its time limit"
    assert wi.SENT_CARD in cards.closed


def test_a_timer_that_wakes_early_waits_out_the_rest(addon, models, cards,
                                                     monkeypatch):
    """A Windows timer can wake a little before the clock says the time is
    up. Woken early, the text must still go at its time, not wait for a
    look."""
    monkeypatch.setattr(sent, "TTL_S", 0.2)
    addon(searches=[found(result())])
    explain()
    assert sent._record is not None
    sent._timer.cancel()                  # the timer, woken early:
    sent._lapse()
    assert sent._record is not None, "dropped before its time"
    deadline = time.monotonic() + 3
    while sent._record is not None and time.monotonic() < deadline:
        time.sleep(0.02)
    assert sent._record is None, "an early wake left the text held"


def test_it_is_kept_no_longer_than_the_add_on_keeps_a_stopped_watch():
    """Ten minutes, as `status_reply` tells the person. Written out: a test
    that reads the constant moves with it."""
    assert 0 < sent.TTL_S <= 10 * 60


def test_a_newer_send_stops_the_older_record_s_timer(monkeypatch):
    """Replaced, the old record's timer is cancelled -- not left counting
    towards a drop of the newer record's card."""
    import threading
    made = []
    real = threading.Timer

    class _Timer(real):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.was_cancelled = False
            made.append(self)

        def cancel(self):
            self.was_cancelled = True
            super().cancel()

    monkeypatch.setattr(threading, "Timer", _Timer)
    sent.remember("a", 1.0, (sent.SentPiece("one", None),))
    sent.remember("b", 1.0, (sent.SentPiece("two", None),))
    assert len(made) == 2, "the timers were not the ones made here"
    assert made[0].was_cancelled, "the older record's timer is still counting"
    assert not made[1].was_cancelled
    assert sent.current().question == "b"


def test_a_card_that_will_not_close_does_not_stop_the_drop(monkeypatch):
    """Every drop callback runs, and the text goes, even if one raises."""
    calls = []

    def _bad():
        raise RuntimeError("card would not close")

    monkeypatch.setattr(sent, "_on_drop", [_bad, lambda: calls.append(1)])
    sent.remember("q", 1.0, (sent.SentPiece("text", None),))
    assert sent.drop() is True
    assert sent.current() is None and calls == [1]


def test_it_is_held_in_memory_only():
    """A restart drops it because nothing is written: the module imports no
    storage, opens no file, and logs nothing."""
    src = (_ROOT / "assistant" / "automation" / "web_intelligence" / "sent.py"
           ).read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported = set()
    calls = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add("." * node.level + (node.module or ""))
        elif isinstance(node, ast.Call):
            calls.add(ast.unparse(node.func))
    assert imported, "walked nothing"
    assert imported <= {"__future__", "threading", "time", "dataclasses",
                        "typing"}, imported
    assert "open" not in calls and not any(c.endswith(".open") for c in calls), calls
    assert not any("log" in c.lower() for c in calls), calls


def test_nothing_of_it_reaches_a_log_or_the_reply(addon, models, cards, caplog):
    caplog.set_level(logging.DEBUG)
    addon(searches=[found(result())])
    explain()
    replies = [ask("sent"), ask("forget_sent")]
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert caplog.records, "nothing was logged -- the check proves nothing"
    assert MARK not in text and "upgrade cost" not in text
    for reply in replies:
        assert MARK not in reply and "app.js" not in reply


@pytest.mark.parametrize("how", ["public", "held", "yes", "no"])
def test_no_explain_card_is_printed_to_the_console(addon, models, cards, capsys, how):
    """The explanation, the pieces waiting for a yes, and "where it is" are
    page text: card only, never the console's scrollback."""
    if how == "public":
        addon(searches=[found(result())])
        explain()
    else:
        _arm(addon, models, cards)
        if how != "held":
            answer(how)
    assert any(MARK in c["body"] for c in cards.secrets), "no card -- proves nothing"
    printed = capsys.readouterr().out
    assert MARK not in printed and "upgrade cost" not in printed


def test_the_sent_card_is_not_printed_to_the_console(addon, models, cards, capsys):
    """Forget must be able to drop it: scrollback would keep it."""
    addon(searches=[found(result())])
    explain()
    capsys.readouterr()
    ask("sent")
    assert MARK in _sent_card(cards), "the card is not shown -- proves nothing"
    printed = capsys.readouterr().out
    assert MARK not in printed and "upgrade cost" not in printed


def test_the_sent_reply_is_not_kept_out_of_history(addon, models, cards):
    """It carries no page text, so it is an ordinary turn -- the card is
    where the text is."""
    from assistant.core import private_output
    addon(searches=[found(result())])
    explain()
    tok = private_output.begin_turn_history()
    try:
        ask("sent")
        assert not private_output.kept_out_of_history()
    finally:
        private_output.end_turn_history(tok)


@pytest.mark.asyncio
async def test_only_a_live_turn_at_this_machine_can_ask(addon, models, cards):
    from tests.test_web_intelligence_live_turn import local
    addon(searches=[found(result())])
    await wi.handle_web_intelligence({"mode": "explain"}, "where is the upgrade cost set")
    with local():
        refused = await actions.execute("web_intelligence", {"mode": "sent"}, "", None)
    assert refused == actions._REFUSAL_NOT_LIVE
    assert cards.shown(wi.SENT_CARD) == []
    with local(), live_dispatch(True):
        shown = await actions.execute("web_intelligence", {"mode": "sent"}, "", None)
    assert shown == wi.SENT_SHOWN and cards.shown(wi.SENT_CARD)


# ─── no notch: nothing asked about, nothing claimed ──────────────────────────
#
# With the notch off, gone silent or not ready, a private card reaches no
# screen. A yes may be asked for only about pieces the person can see, and no
# reply may say something is on a card that is not.

def _claims_a_card(reply: str) -> bool:
    return "card" in reply.lower()


def test_without_the_notch_nothing_is_asked_and_nothing_sent(addon, models, cards):
    cards.showing = False
    addon(searches=[found(result(public=False))])
    reply = explain()
    assert held() is None, "a yes was armed about pieces nobody can see"
    assert cards.shown(wi.SNIPPETS_CARD) == []
    assert models.syntheses == []
    assert wi.HELD_NOT_SHOWN in reply and wi.TURN_ON_NOTCH in reply
    assert "line 12" in reply, "where it is still comes from the add-on"
    # Not public, and no card to put its name on: the name is said nowhere.
    assert "app.js" not in reply and ex.PRIVATE_FILE in reply
    assert MARK not in reply and not _claims_a_card(reply)
    # The file name is page text: the turn stays out of model history.
    assert private_output.kept_out_of_history()
    # A "yes" now answers nothing, and sends nothing.
    assert answer("yes") is None
    assert models.syntheses == [] and sent.current() is None


def test_a_yes_after_the_notch_went_away_sends_nothing(addon, models, cards):
    _arm(addon, models, cards)
    cards.showing = False
    reply = answer("yes")
    assert reply == f"{wi.YES_NOT_SHOWN} {wi.TURN_ON_NOTCH}"
    assert models.syntheses == [] and sent.current() is None
    assert not _claims_a_card(reply)


def test_a_card_lost_between_the_check_and_the_show_takes_the_question_back(
        addon, models, cards, monkeypatch):
    addon(searches=[found(result(public=False))])
    monkeypatch.setattr(cards, "secret", lambda *a, **k: (_ for _ in ()).throw(
        RuntimeError("pipe gone")))
    reply = explain()
    assert held() is None and models.syntheses == []
    assert wi.HELD_NOT_SHOWN in reply and not _claims_a_card(reply)


def test_an_explanation_whose_card_vanished_is_not_said_to_be_on_one(
        addon, models, cards, monkeypatch):
    import assistant.llm.contracts as contracts
    _arm(addon, models, cards)
    synth = contracts.ask_for_synthesis

    async def _notch_goes(prompt, **kw):
        cards.showing = False
        return await synth(prompt, **kw)

    monkeypatch.setattr(contracts, "ask_for_synthesis", _notch_goes)
    reply = answer("yes")
    assert len(models.syntheses) == 1
    assert reply.startswith(wi.EXPLANATION_NOT_SHOWN) and wi.TURN_ON_NOTCH in reply
    assert MARK not in reply and EXPLANATION not in reply
    assert not _claims_a_card(reply)
    assert cards.shown(wi.EXPLAIN_CARD) == []


def _many():
    return [result(name=f"f{i}.js", line=i + 1) for i in range(5)]


def test_where_it_is_says_the_rest_are_on_a_card_only_when_they_are(
        addon, models, cards):
    addon(searches=[found(*_many())])
    shown = explain()
    assert shown.endswith(wi.REST_ON_CARD) and cards.shown(wi.DETAILS_CARD)
    cards.showing = False
    addon(searches=[found(*_many())])
    hidden = explain()
    assert not _claims_a_card(hidden) and "2 more" in hidden


def test_where_it_is_does_not_say_there_is_more_when_the_places_share_a_line(
        addon, models, cards):
    """Five places, two locations: all are named, so nothing is left for the card."""
    five = [{**result(line=9), "column": 100 * i + 1} for i in range(4)] + [result(line=2)]
    addon(searches=[found(*five)])
    shown = explain()
    assert cards.shown(wi.DETAILS_CARD), "no card"
    assert not shown.endswith(wi.REST_ON_CARD) and "more" not in shown
    assert shown.count("line 9") == 1 and shown.count("line 2") == 1


def test_what_was_sent_is_not_said_to_be_on_a_card_without_the_notch(
        addon, models, cards):
    addon(searches=[found(result())])
    explain()
    cards.showing = False
    reply = ask("sent")
    assert reply == f"{wi.SENT_NOT_SHOWN} {wi.TURN_ON_NOTCH}"
    assert cards.shown(wi.SENT_CARD) == []
    assert sent.current() is not None, "the record is not dropped by not showing it"
    assert not _claims_a_card(reply)


def test_the_bus_says_no_card_shows_unless_a_viewer_says_so():
    from assistant.io.ui_bus import UiBus
    bus = UiBus()
    assert bus.can_show_private() is False, "no viewer, yet a card 'shows'"
    bus.set_viewer(lambda: True)
    assert bus.can_show_private() is True
    bus.set_viewer(lambda: 1)
    assert bus.can_show_private() is False, "only True is a yes"

    def _boom():
        raise RuntimeError("x")
    bus.set_viewer(_boom)
    assert bus.can_show_private() is False
    bus.set_viewer(None)
    assert bus.can_show_private() is False


# ─── a yes is about the card in front ────────────────────────────────────────
#
# The notch shows one private card: the newest open one. A yes may send only
# while the card showing those pieces is that one -- not when a later private
# card covers it, the person closed it, or it shows something else.

def test_a_yes_sends_nothing_while_a_newer_private_card_covers_the_pieces(
        addon, models, cards):
    _arm(addon, models, cards)
    assert wi._show("Web Intelligence: failures", "a list", wi.DETAILS_CARD)
    reply = answer("yes")
    assert models.syntheses == [] and sent.current() is None
    assert reply == wi.PIECES_NOT_IN_FRONT
    assert held() is None and not cards.is_open(wi.SNIPPETS_CARD)
    assert MARK not in reply


def test_a_yes_sends_once_the_covering_card_has_closed(addon, models, cards):
    _arm(addon, models, cards)
    wi._show("Web Intelligence: failures", "a list", wi.DETAILS_CARD)
    cards.close_card(wi.DETAILS_CARD, "done")
    answer("yes")
    assert len(models.syntheses) == 1, "the pieces were in front again"


def test_a_yes_after_the_person_closed_the_pieces_card_sends_nothing(
        addon, models, cards):
    _arm(addon, models, cards)
    cards.close_card(wi.SNIPPETS_CARD, "done")       # Close, on the card
    assert answer("yes") == wi.PIECES_NOT_IN_FRONT
    assert models.syntheses == []


def test_a_yes_sends_nothing_when_the_card_shows_other_pieces(addon, models, cards):
    _arm(addon, models, cards)
    cards.secret(wi.SNIPPETS_CARD, "web_intelligence", wi.PIECES_TITLE,
                 "something else", [])
    assert answer("yes") == wi.PIECES_NOT_IN_FRONT
    assert models.syntheses == []


def test_the_newest_private_card_is_in_front_even_when_opened_again():
    """The bus orders cards as the notch does: opened again, a card moves to
    the front, and a restarted notch is given them in that order."""
    from assistant.io.ui_bus import UiBus
    bus = UiBus()
    bus.secret("a", "k", "A", "body a", [])
    bus.secret("b", "k", "B", "body b", [])
    assert bus.private_on_top("b", "body b") and not bus.private_on_top("a", "body a")
    bus.secret("a", "k", "A", "body a", [])
    assert bus.private_on_top("a", "body a") and not bus.private_on_top("b", "body b")
    assert [e["card_id"] for e in bus.replay() if "card_id" in e] == ["b", "a"]
    bus.confirm("q", "Send it?", ("yes", "no"))      # a question is not a private card
    assert bus.private_on_top("a", "body a")
    assert not bus.private_on_top("a", "body b")
    bus.close_card("a", "done")
    assert bus.private_on_top("b", "body b")
    bus.close_card("b", "done")
    assert not bus.private_on_top("b", "body b")


def test_in_front_is_about_the_card_named_not_only_its_text():
    """Two private cards showing the same text: only the newest is in front,
    so a yes about the other sends nothing."""
    from assistant.io.ui_bus import UiBus
    bus = UiBus()
    bus.secret("a", "k", "A", "same body", [])
    bus.secret("b", "k", "B", "same body", [])
    assert bus.private_on_top("b", "same body")
    assert not bus.private_on_top("a", "same body")


def test_the_yes_no_card_names_the_pieces_card_as_its_own(addon, models, cards,
                                                          monkeypatch):
    """The confirm event carries `private`: the notch offers that card, and
    only it, from the question."""
    import assistant.pending as pending_mod
    monkeypatch.setattr(pending_mod, "_ui_bus", cards)
    seen: list = []
    cards.subscribe(seen.append)
    with cards.turn():
        _arm(addon, models, cards)
        cards.reply(ex.NEEDS_YES, "r1")
    (confirm,) = [e for e in seen if e["type"] == "confirm"]
    assert confirm["private"] == wi.SNIPPETS_CARD
    assert confirm["card_id"] == actions.pending_web_snippet.card_id


def test_a_question_with_no_card_of_its_own_names_none():
    from assistant.io.ui_bus import UiBus
    from assistant.core.principal import LOCAL_PRINCIPAL, current_principal
    bus = UiBus()
    seen: list = []
    bus.subscribe(seen.append)
    token = current_principal.set(LOCAL_PRINCIPAL)
    try:
        bus.secret("studio_token", "studio_token", "Token", "tk", [])
        with bus.turn():
            bus.arm_confirm("pending:x:1", ("yes", "no"))
            bus.reply("Delete it?", "r1")
    finally:
        current_principal.reset(token)
    (confirm,) = [e for e in seen if e["type"] == "confirm"]
    assert "private" not in confirm


def test_a_link_made_after_the_question_is_shown_updates_it_in_place():
    from assistant.io.ui_bus import UiBus
    from assistant.core.principal import LOCAL_PRINCIPAL, current_principal
    bus = UiBus()
    seen: list = []
    bus.subscribe(seen.append)
    token = current_principal.set(LOCAL_PRINCIPAL)
    try:
        with bus.turn():
            bus.arm_confirm("pending:q:1", ("yes", "no"))
            bus.reply("Send it?", "r1")
        bus.link_private("pending:q:1", "card")
        bus.link_private("pending:none:1", "card")      # not on screen: nothing sent
    finally:
        current_principal.reset(token)
    confirms = [e for e in seen if e["type"] == "confirm"]
    assert [c.get("private") for c in confirms] == [None, "card"]
    assert [e for e in bus.replay() if e.get("card_id") == "pending:q:1"][0][
        "private"] == "card"
    bus.close_card("pending:q:1", "closed")
    assert bus._links == {"pending:none:1": "card"}


# ─── the pieces card lives as long as its question ───────────────────────────

def test_the_pieces_card_closes_when_the_question_lapses_unread(
        addon, models, cards, monkeypatch):
    """Nothing reads the question after it lapses: the sweeper closes it."""
    import assistant.pending as pending_mod
    monkeypatch.setattr(pending_mod, "_ui_bus", cards)
    _arm(addon, models, cards)
    assert cards.is_open(wi.SNIPPETS_CARD)
    actions.pending_web_snippet._ts -= actions.pending_web_snippet.timeout + 1
    assert pending_mod.pending_registry.close_expired_cards() >= 1
    assert wi.SNIPPETS_CARD in cards.closed
    assert not cards.is_open(wi.SNIPPETS_CARD)


def test_the_pieces_card_closes_when_the_lapsed_question_is_read(
        addon, models, cards, monkeypatch):
    import assistant.pending as pending_mod
    monkeypatch.setattr(pending_mod, "_ui_bus", cards)
    _arm(addon, models, cards)
    actions.pending_web_snippet._ts -= actions.pending_web_snippet.timeout + 1
    assert held() is None
    assert not cards.is_open(wi.SNIPPETS_CARD)


def test_the_pieces_card_stays_while_the_question_is_open(
        addon, models, cards, monkeypatch):
    import assistant.pending as pending_mod
    monkeypatch.setattr(pending_mod, "_ui_bus", cards)
    _arm(addon, models, cards)
    pending_mod.pending_registry.close_expired_cards()
    assert cards.is_open(wi.SNIPPETS_CARD)
    assert actions.pending_web_snippet.attached_cards == (wi.SNIPPETS_CARD,)


def test_an_attached_card_closes_when_its_question_is_replaced_or_cleared(monkeypatch):
    """The mechanism on its own, on a state of its own."""
    import assistant.pending as pending_mod
    from assistant.io.ui_bus import UiBus
    bus = UiBus()
    monkeypatch.setattr(pending_mod, "_ui_bus", bus)
    state = pending_mod.PendingState("attach_probe", timeout=60.0)
    state.attach_card("x")                            # not armed: ignored
    assert state.attached_cards == ()
    state.set({"n": 1}, principal="local")
    bus.secret("x", "k", "X", "one", [])
    state.attach_card("x")
    state.set({"n": 2}, principal="local")            # replaced
    assert not bus.is_open("x") and state.attached_cards == ()
    bus.secret("x", "k", "X", "two", [])
    state.attach_card("x")
    state.clear()
    assert not bus.is_open("x")


# ─── setup when the Studio daemon is off ─────────────────────────────────────

@pytest.fixture
def home(tmp_path, monkeypatch):
    from assistant.io.api import webintel_ws
    real = webintel_ws.token_path
    monkeypatch.setattr(webintel_ws, "token_path",
                        lambda h=None: real(tmp_path if h is None else h))
    return tmp_path


def _daemon(monkeypatch, *, enabled, serving, port=8787):
    from assistant import config
    from assistant.io.api import server

    class _L:
        tasks = {"local": object(), **({"webintel": object()} if serving else {})}

    monkeypatch.setattr(config, "STUDIO_API_ENABLED", enabled)
    monkeypatch.setattr(config, "STUDIO_API_PORT", port)
    monkeypatch.setattr(server, "current_listeners",
                        lambda: _L() if enabled else None)


def test_setup_with_the_daemon_off_says_how_to_turn_it_on(home, cards, monkeypatch):
    from assistant.io.api import webintel_ws
    _daemon(monkeypatch, enabled=False, serving=False)
    reply = ask("setup")
    token = webintel_ws.read_token(home)
    assert "/set studio_api_enabled true" in reply and "Restart TENKA" in reply
    assert cards.secrets[-1]["body"] == token, "the token is still given"
    assert token not in reply


def test_setup_with_the_daemon_on_but_not_serving_says_so(home, cards, monkeypatch):
    _daemon(monkeypatch, enabled=True, serving=False)
    reply = ask("setup")
    assert "/set studio_api_enabled" not in reply
    assert wi.SOCKET_NOT_RUNNING in reply


def test_setup_with_the_socket_serving_gives_only_the_steps(home, cards, monkeypatch):
    _daemon(monkeypatch, enabled=True, serving=True)
    reply = ask("setup")
    assert "/set studio_api_enabled" not in reply
    assert wi.SOCKET_NOT_RUNNING not in reply
    assert "Connect" in reply


def test_a_changed_port_is_said(home, cards, monkeypatch):
    _daemon(monkeypatch, enabled=True, serving=True, port=9000)
    assert "9004" in ask("setup")
    _daemon(monkeypatch, enabled=True, serving=True)
    assert "8791" not in ask("setup")


def test_new_token_says_it_too(home, cards, monkeypatch):
    _daemon(monkeypatch, enabled=False, serving=False)
    assert "/set studio_api_enabled true" in ask("new_token")


# ─── the Studio transcript: page turns only at this machine ──────────────────

PAGE_Q = "where is the upgrade cost set"
PAGE_A = "ZQXPAGEREPLY doubles each level"


@pytest.fixture()
def repo(tmp_path, monkeypatch):
    """A real database file, every migration run. The page turn is the
    session's last, so it would be the list's title."""
    from assistant import memory
    from assistant.storage.db import Database
    from assistant.storage.repos.memory import MemoryRepo
    db = Database(tmp_path / "m.db")
    rows = [("thanks", "small_talk", "Any time.", 0),
            (PAGE_Q, "web_intelligence", PAGE_A, 1)]
    for i, (q, intent, a, page) in enumerate(rows):
        db.execute(
            "INSERT INTO conversations (timestamp, user_input, intent, response, "
            "session_id, page_derived) VALUES (?, ?, ?, ?, ?, ?)",
            (f"2026-12-18T10:0{i}:00", q, intent, a, "s1", page))
    db.execute(
        "INSERT INTO conversations (timestamp, user_input, intent, response, "
        "session_id, page_derived) VALUES (?, ?, ?, ?, ?, ?)",
        ("2026-12-18T09:00:00", PAGE_Q, "web_intelligence", PAGE_A, "s0", 1))
    db.commit()
    r = MemoryRepo(db, tmp_path)
    monkeypatch.setattr(memory, "_get_repo", lambda: r)
    try:
        yield r
    finally:
        db._conn.close()


def _runtime():
    from assistant.actions.studio_runtime import LiveChatRuntime
    return object.__new__(LiveChatRuntime)


@pytest.mark.parametrize("said", [None, False, 1, "True"])
def test_the_transcript_leaves_page_turns_out_unless_this_machine_said_so(repo, said):
    kw = {} if said is None else {"at_this_machine": said}
    detail = run(_runtime().conversation("s1", **kw))
    text = repr(detail)
    assert "thanks" in text, "the transcript lost its ordinary turns"
    assert PAGE_Q not in text and "ZQXPAGEREPLY" not in text


def test_the_person_at_this_machine_sees_them(repo):
    text = repr(run(_runtime().conversation("s1", at_this_machine=True)))
    assert PAGE_Q in text and "ZQXPAGEREPLY" in text


def test_a_conversation_of_only_page_turns_is_not_found_from_elsewhere(repo):
    assert run(_runtime().conversation("s0")) is None
    assert run(_runtime().conversation("s0", at_this_machine=True)) is not None


def test_the_list_leaves_them_out_too(repo):
    """The list's title is the session's last question and its count is the
    number of turns: both would say a page turn was there."""
    listed = {c.conversation_id: c for c in run(_runtime().conversations())}
    assert set(listed) == {"s1"}
    assert listed["s1"].message_count == 1 and PAGE_Q not in listed["s1"].title
    here = {c.conversation_id: c
            for c in run(_runtime().conversations(at_this_machine=True))}
    assert set(here) == {"s0", "s1"}
    assert here["s1"].message_count == 2 and here["s1"].title == PAGE_Q


@pytest.mark.parametrize("flag", [1, "True", "yes", object()])
def test_the_session_list_shows_page_turns_only_for_exactly_true(repo, flag):
    """The repository's own check, below the runtime's `here`: a truthy value
    that is not True counts nothing a page wrote and titles nothing with it."""
    def _s1(**kw):
        return {s["session_id"]: s for s in repo.list_conversation_sessions(20, **kw)}

    hidden = _s1(include_page_derived=flag)
    assert set(hidden) == {"s1"} and hidden["s1"]["turn_count"] == 1
    assert hidden["s1"]["last_input"] != PAGE_Q
    shown = _s1(include_page_derived=True)
    assert shown["s1"]["turn_count"] == 2 and "s0" in shown, "control"


def _get_on(policy_name: str, path: str):
    from assistant.io.api.app import create_app
    from assistant.io.api.security import COOKIE_NAME
    from assistant.io.api.vault import Capability, TokenVault
    from tests.fakes.api_client import DEV_ORIGINS, ApiTestClient
    from tests.fakes.studio_runtime import build_fake_runtime
    from tests.test_6b_listener_matrix import ALL_LISTENERS, LISTENER_PORTS
    import tempfile

    vault = TokenVault(pathlib.Path(tempfile.mkdtemp(prefix="wi-vault-")))
    token = vault.issue("studio", frozenset(Capability))
    runtime = build_fake_runtime()
    app = create_app(runtime, vault, origins=list(DEV_ORIGINS),
                     listener_policies=dict(ALL_LISTENERS))
    client = ApiTestClient(
        app, base_url=f"http://127.0.0.1:{LISTENER_PORTS[policy_name]}")
    client.cookies.set(COOKIE_NAME, token)
    return client.get(path), runtime


@pytest.mark.parametrize("path", ["/v1/chat/conversations",
                                  "/v1/chat/conversations/c1"])
def test_the_route_says_this_machine_only_on_the_loopback_listener(path):
    response, runtime = _get_on("local", path)
    assert response.status_code == 200, response.text
    assert runtime.chat.read_at_this_machine == [True]


@pytest.mark.parametrize("policy_name", ["tailnet", "funnel"])
@pytest.mark.parametrize("path", ["/v1/chat/conversations",
                                  "/v1/chat/conversations/c1"])
def test_the_route_says_not_here_over_a_tunnel(policy_name, path):
    response, runtime = _get_on(policy_name, path)
    if response.status_code != 200:
        # Refused outright on this listener: nothing was read at all.
        assert runtime.chat.read_at_this_machine == []
        return
    assert runtime.chat.read_at_this_machine == [False]


def test_at_least_one_tunnel_reads_the_transcript():
    """Otherwise the test above checks refusals only."""
    response, runtime = _get_on("tailnet", "/v1/chat/conversations/c1")
    assert response.status_code == 200, response.text
    assert runtime.chat.read_at_this_machine == [False]


@pytest.mark.parametrize("method", ["conversation", "conversations"])
def test_the_real_runtime_the_protocol_and_the_fake_agree(method):
    from assistant.actions.studio_runtime import LiveChatRuntime
    from assistant.io.api.runtime import ChatRuntime
    from tests.fakes.studio_runtime import FakeChatRuntime
    from tests.test_runtime_signature_conformance import _accepted_kwargs

    want = _accepted_kwargs(getattr(ChatRuntime, method))
    assert "at_this_machine" in want
    assert _accepted_kwargs(getattr(LiveChatRuntime, method)) == want
    assert _accepted_kwargs(getattr(FakeChatRuntime, method)) == want


def test_the_route_passes_nothing_the_runtime_cannot_take():
    from assistant.actions.studio_runtime import LiveChatRuntime
    from tests.test_runtime_signature_conformance import _accepted_kwargs

    src = (_ROOT / "assistant" / "io" / "api" / "routes" / "chat.py"
           ).read_text(encoding="utf-8")
    calls = [n for n in ast.walk(ast.parse(src))
             if isinstance(n, ast.Call)
             and getattr(n.func, "attr", None) in ("conversation", "conversations")]
    assert len(calls) == 2, "walked nothing"
    for call in calls:
        passed = {kw.arg for kw in call.keywords if kw.arg}
        assert passed == {"at_this_machine"}, passed
        assert passed <= _accepted_kwargs(getattr(LiveChatRuntime, call.func.attr))
