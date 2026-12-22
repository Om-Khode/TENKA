"""Web Intelligence handler — what one watched browser tab loaded.

The add-on records a tab when the person presses Watch in it, and answers
questions over its own socket. This handler answers the ones that need no
model, from the add-on's own data.

Two places, two kinds of text:

- **The reply** is spoken, shown, logged and saved, and recent replies go back
  to a model as conversation history. So it is built only from this module's
  own words and from numbers that were checked: counts, status codes, and the
  kind of each request through a fixed table. Nothing a page or its server
  wrote reaches it -- no URL, host, header or error string.
- **The private card** in the notch carries the details: the redacted URLs,
  the hosts that were not allowed, the error codes, the pieces of files.
  Those are the person's to read; they are never logged and never printed
  to the console, whose scrollback would outlive Stop. (The add-on's token,
  which TENKA itself made, is also printed, so it can be copied.)

Who may ask: only the person at this machine, in a live turn. `actions.execute`
enforces that (`LIVE_TURN_ONLY`) before this runs; nothing here re-checks it.

Modes:
  `setup`    — show the add-on's token privately; mint one only if none
               exists, so a misheard request cannot break a working pairing.
  `new_token`— replace the token; the add-on must be given the new one.
  `status`   — is it connected, and what is being watched.
  `failures` — the requests that failed.
  `requests` — every request recorded.
  `stop`     — stop the watch; the add-on drops what it recorded.
  `undo`     — nothing has been changed, so there is nothing to undo.
  `explain`  — why or where the page does something, from its own files
               (`automation/web_intelligence/explain.py`). Pieces that are not
               public, or may hold a secret, go on a private card and reach a
               model only after the person says yes here (`pending_web_snippet`,
               answered by `handle_pending_web_snippet`). A reply that carries
               anything from the page is kept out of model history.
  `sent`     — what the last explanation sent to a model, exactly, on a
               private card (`automation/web_intelligence/sent.py`).
  `forget_sent` — drop TENKA's copy of it. Nothing can be unsent.
"""

import logging
import re
from collections import Counter

from .registry import tool_registry

logger = logging.getLogger("actions")

MODES = ("setup", "new_token", "status", "failures", "requests", "stop", "undo",
         "explain", "sent", "forget_sent")

#: One card per answer, so checking the watch does not replace a list of
#: failures the person is still reading.
DETAILS_CARD = "webintel_details"
STATUS_CARD = "webintel_status"
TOKEN_CARD = "webintel_token"
#: The pieces waiting for a yes, and an explanation built from such pieces.
SNIPPETS_CARD = "webintel_snippets"
EXPLAIN_CARD = "webintel_explanation"
#: What the last explanation sent to a model.
SENT_CARD = "webintel_sent"

#: Lines on the details card. The rest are counted, not shown.
CARD_LINES = 60

# ─── Sentences ───────────────────────────────────────────────────────────────

NOT_CONNECTED = ("The Web Intelligence add-on isn't connected. Open it in "
                 "your browser and press Connect, or ask me to set it up.")
NO_ANSWER = "The add-on didn't answer in time. Try again in a moment."
ADDON_ERROR = "The add-on couldn't answer that, so I won't guess."
BAD_REPLY = "The add-on sent an answer I couldn't read, so I won't guess."
WATCH_CHANGED = ("The watch ended while I was reading it. Start a new one "
                 "and ask again.")
NO_WATCH = ("Nothing is being watched. Press the Web Intelligence button on "
            "the page, choose Watch this tab, then ask again.")
NOTHING_TO_UNDO = ("Nothing has been changed on any page, so there's nothing "
                   "to undo. Web Intelligence only reads.")
CANT_ASK_NOW = ("Another question is waiting on an answer, so I sent nothing. "
                "Ask me again after it.")
UNKNOWN_MODE = ("I can set up Web Intelligence, check the watch, list the "
                "requests or the failed ones, or stop watching.")
SEE_CARD = "The list is on a private card in the notch."
#: Said instead of SEE_CARD when no private card can be shown.
CANT_SHOW = ("I can't show the details: the notch isn't showing, and they "
             "aren't read aloud or printed.")
#: What to turn on, said whenever a card could not be shown.
TURN_ON_NOTCH = ("Turn the notch on (the overlay_enabled preference) and "
                 "restart TENKA; if it can't start, TENKA's console says why.")
#: A yes arrived while the card of what it would send was not the one the
#: person could open (closed, or under a newer private card): nothing sent.
PIECES_NOT_IN_FRONT = ("The card with what I'd send wasn't the one on show "
                       "any more, so I sent nothing. Ask again to see it.")
#: The pieces needing a yes could not be shown, so nothing was asked.
HELD_NOT_SHOWN = ("Some of what I found isn't public, and I can't show it to "
                  "you, so I sent nothing and I'm not asking.")
#: A yes arrived, but the explanation could not be shown: nothing sent.
YES_NOT_SHOWN = ("I can't show you the answer right now, so I sent nothing.")
#: The explanation was made but cannot be shown; it is not read out either.
EXPLANATION_NOT_SHOWN = ("I sent it, but I can't show you the explanation, and "
                         "it isn't read aloud because it uses text that isn't "
                         "public.")
SENT_NOT_SHOWN = "I can't show what I sent: the notch isn't showing."
#: Beside "where it is", when the rest are on a card.
REST_ON_CARD = "The rest are on a private card."
#: "Yes?" -- a yes or a no asked back as a question is not an answer.
ASKED_NOT_ANSWERED = ("That sounded like a question, so I sent nothing. Ask "
                      "again and answer yes or no.")
SENT_SHOWN = ("What I last sent to the model is on a private card. Say "
              "forget what you sent to drop my copy.")
NOTHING_SENT = "I'm not holding anything I sent to a model from this watch."
SENT_FORGOTTEN = ("Dropped my copy of what I sent. The model already had it; "
                  "that can't be undone.")
NOTHING_TO_FORGET = "I wasn't holding anything I sent."
#: Said on the card beside a piece that went without asking.
SENT_PUBLIC = "public, sent without asking"

_INSTALL_STEPS = (
    "1. In your browser, press the TENKA Web Intelligence toolbar button.\n"
    "2. Paste the token and press Connect."
)

#: The add-on's socket is served by the Studio daemon, which is off by
#: default. A token alone would then never connect.
STUDIO_OFF = (
    "The add-on connects through TENKA's Studio server, which is off. First:\n"
    "1. Type /set studio_api_enabled true in the chat.\n"
    "2. Restart TENKA.\n"
    "Then, in the browser:"
)
SOCKET_NOT_RUNNING = (
    "The add-on's connection point isn't running, though Studio is switched "
    "on. It starts with TENKA: restart TENKA. If the add-on still can't "
    "connect, TENKA's log says why."
)

# What a request was, said aloud. A fixed table: the add-on's type string is
# never spoken itself, so an unexpected one is "other".
_TYPE_WORDS = {
    "main_frame": "page", "sub_frame": "frame", "script": "script",
    "stylesheet": "stylesheet", "image": "image", "imageset": "image",
    "font": "font", "media": "media file", "xmlhttprequest": "data request",
    "json": "data request", "websocket": "socket", "beacon": "beacon",
    "ping": "beacon",
}

# The browser's code for a request the page or the browser cancelled. Said as
# that, never as the server failing.
_CANCELLED = frozenset({"NS_BINDING_ABORTED", "NS_ERROR_ABORT"})


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _join(parts: list[str]) -> str:
    if len(parts) <= 1:
        return "".join(parts)
    return ", ".join(parts[:-1]) + " and " + parts[-1]


# ─── The reply: counts and fixed words only ──────────────────────────────────

def _context_sentences(watch: dict, omitted: int, unreadable: int) -> list[str]:
    said = []
    left_out = omitted + unreadable
    if left_out:
        said.append(f"{left_out} more {'was' if left_out == 1 else 'were'} "
                    f"left out to keep the reply small.")
    missed = len(watch["missed_hosts"]) + watch["unshown_hosts"]
    if missed:
        said.append(
            f"{_plural(missed, 'other site')} on the page "
            f"{'was' if missed == 1 else 'were'} not allowed, so I can't see "
            f"{'its' if missed == 1 else 'their'} requests.")
    if watch["state"] == "recording":
        said.append("It's still recording.")
    return said


def failures_reply(watch: dict, listing) -> str:
    """What failed, in words of this module's own and checked numbers."""
    statuses: Counter = Counter()
    cancelled = blocked = network = 0
    for f in listing:
        error = f["error"]
        if error is None and f["status"] is not None:
            statuses[f["status"]] += 1
        elif error in _CANCELLED:
            cancelled += 1
        elif error is not None and "BLOCKED" in error.upper():
            blocked += 1
        else:
            network += 1

    total = len(listing)
    if total == 0:
        head = ("Nothing failed on the watched page."
                if not (listing.omitted or listing.unreadable)
                else "Requests failed, but none of them fit in the add-on's reply.")
        return " ".join([head] + _context_sentences(
            watch, listing.omitted, listing.unreadable))

    parts = [f"{n} got {code}" for code, n in statuses.most_common(3)]
    rest = sum(statuses.values()) - sum(n for _, n in statuses.most_common(3))
    if rest:
        parts.append(f"{rest} got other error codes")
    if network:
        parts.append(f"{network} never got an answer")
    if blocked:
        parts.append(f"{blocked} {'was' if blocked == 1 else 'were'} blocked "
                     f"by the browser")
    if cancelled:
        parts.append(f"{cancelled} {'was' if cancelled == 1 else 'were'} "
                     f"cancelled before finishing, which isn't a server error")
    head = f"{_plural(total, 'request')} failed" + (f": {_join(parts)}." if parts else ".")
    return " ".join([head, SEE_CARD]
                    + _context_sentences(watch, listing.omitted, listing.unreadable))


def requests_reply(watch: dict, listing) -> str:
    total = len(listing)
    if total == 0:
        head = ("Nothing has been recorded on the watched page yet."
                if not (listing.omitted or listing.unreadable)
                else "Requests were recorded, but none of them fit in the add-on's reply.")
        return " ".join([head] + _context_sentences(
            watch, listing.omitted, listing.unreadable))
    kinds: Counter = Counter(_TYPE_WORDS.get(r["type"], "other") for r in listing)
    top = [(w, n) for w, n in kinds.most_common() if w != "other"][:4]
    shown = sum(n for _, n in top)
    parts = [_plural(n, w) for w, n in top]
    if total - shown:
        parts.append(f"{total - shown} other{'' if total - shown == 1 else 's'}")
    cached = sum(1 for r in listing if r["from_cache"])
    failed = sum(1 for r in listing if r["status"] is not None and r["status"] >= 400)
    head = f"I recorded {_plural(total, 'request')}"
    head += f": {_join(parts)}." if parts else "."
    extra = []
    if cached:
        extra.append(f"{cached} came from the cache")
    if failed:
        extra.append(f"{failed} got an error status")
    said = [head]
    if extra:
        said.append(_join(extra) + ".")
    said.append(SEE_CARD)
    return " ".join(said + _context_sentences(watch, listing.omitted, listing.unreadable))


def status_reply(watch: dict) -> str:
    if watch["state"] == "idle":
        return NO_WATCH
    head = ("I'm recording the watched tab now." if watch["state"] == "recording"
            else "The recording has stopped; the add-on keeps what it caught "
                 "for up to ten minutes.")
    return " ".join([head] + _context_sentences(
        {**watch, "state": "held"}, 0, 0))


# ─── The private card: the details ───────────────────────────────────────────

def _card_head(watch: dict) -> list[str]:
    lines = []
    if watch.get("page_url"):
        lines.append(f"Page: {watch['page_url']}")
    if watch["missed_hosts"]:
        lines.append("Not allowed, so not recorded: "
                     + ", ".join(watch["missed_hosts"]))
    if watch["unshown_hosts"]:
        lines.append(f"Not allowed, not named here: {watch['unshown_hosts']} more")
    return lines


def _tail(lines: list[str], total_hidden: int) -> list[str]:
    shown = lines[-CARD_LINES:]
    hidden = len(lines) - len(shown) + total_hidden
    return ([f"({hidden} older not shown)"] if hidden else []) + shown


def failures_card(watch: dict, listing) -> str:
    rows = []
    for f in listing:
        what = f["error"] or (str(f["status"]) if f["status"] is not None else "?")
        row = f"{what}  {f['method']} {f['type']}  {f['url']}"
        for name, value in f["headers"].items():
            row += f"\n    {name}: {value}"
        rows.append(row)
    return "\n".join(_card_head(watch)
                     + _tail(rows, listing.omitted + listing.unreadable))


def requests_card(watch: dict, listing) -> str:
    rows = [
        f"{r['status'] if r['status'] is not None else '-'}  {r['type']}"
        f"{'  (cache)' if r['from_cache'] else ''}  {r['url']}"
        for r in listing
    ]
    return "\n".join(_card_head(watch)
                     + _tail(rows, listing.omitted + listing.unreadable))


def _can_show() -> bool:
    """Would a private card reach the person's screen now? (`ui_bus`, fail
    closed: the notch off, gone silent, or not ready all say no.)"""
    try:
        from ..io.ui_bus import ui_bus
        return ui_bus.can_show_private()
    except Exception:
        return False


def _show(title: str, body: str, card_id: str = DETAILS_CARD) -> bool:
    """Details to the person only: the notch's private card. Never a log line
    and never the console -- every body here holds text a page or its server
    wrote (addresses, pieces of files, an explanation built from them), and
    the console's scrollback would keep it after Stop or "forget".

    True only if the card was put where the person can see it. A reply may
    say "it's on a private card" only when this returned True."""
    if not body or not _can_show():
        return False
    try:
        from ..io.ui_bus import ui_bus
        ui_bus.secret(card_id, "web_intelligence", title, body, [])
        return True
    except Exception as e:
        logger.warning(f"[ACTIONS] web intelligence card not shown: {type(e).__name__}")
        return False


def _card_or_not(reply: str, shown: bool) -> str:
    """A listing reply, with its "on a private card" only if it is."""
    if shown:
        return reply
    return reply.replace(SEE_CARD, f"{CANT_SHOW} {TURN_ON_NOTCH}")


def _close(card_id: str) -> None:
    try:
        from ..io.ui_bus import ui_bus
        ui_bus.close_card(card_id, "removed")
    except Exception as e:
        logger.warning(f"[ACTIONS] web intelligence card not closed: {type(e).__name__}")


def _show_token(token: str) -> None:
    """On the console and a private card -- never in a reply (KI-48)."""
    print(f"\n  Web Intelligence token: {token}\n")
    try:
        from ..io.ui_bus import ui_bus
        ui_bus.secret(TOKEN_CARD, "webintel_token", "Web Intelligence token",
                      token, [], note="Copy it into the add-on and press Connect.")
    except Exception as e:
        logger.warning(f"[ACTIONS] web intelligence token card not shown: {type(e).__name__}")


# ─── Explain: the reply, the cards, the question waiting for a yes ───────────

def _question(params, llm_response) -> str:
    """The person's words. The transcription when there is one -- the
    classifier's `question` is its own paraphrase -- else the parameter."""
    if isinstance(llm_response, str) and llm_response.strip():
        return llm_response
    q = params.get("question") if isinstance(params, dict) else None
    return q if isinstance(q, str) else ""


def _places_card(places) -> str:
    """The pieces as the person reads them: for each, a header (the column, and
    why it needs a yes -- neither is in the sent text), then exactly the text
    `gate.for_model` gives for it. That is the function the model's prompt and
    the record of what was sent use too, so what is approved is what is sent,
    addresses replaced and all, and the file and line are said once, in it.

    The card text equals what is sent except for one thing: on its way to the
    model `core/fence.py _neutralise` escapes a fence-shaped tag inside a piece
    (a page cannot spell the delimiters), which the card does not show."""
    from ..automation.web_intelligence import gate
    rows = []
    for p in places:
        head = f"column {p.column}"
        if p.reason:
            head += f"  -- needs your yes: {p.reason}"
        rows.append(f"{head}\n{gate.for_model(p)}")
    return "\n\n".join(rows)


PIECES_TITLE = "Web Intelligence: send this to the model?"


def _pieces_in_front(held) -> bool:
    """Is the card showing `held`'s pieces, exactly, the private card the
    person can open now? (`ui_bus.private_on_top`; fails closed.)"""
    try:
        from ..io.ui_bus import ui_bus
        return ui_bus.private_on_top(SNIPPETS_CARD, _places_card(held.places))
    except Exception:
        return False


def _drop_held() -> None:
    """End a question waiting for a yes, and close its card. What it held --
    page text -- is dropped with it."""
    import assistant.actions as _act
    from ..pending import try_clear
    try_clear(_act.pending_web_snippet)
    _close(SNIPPETS_CARD)


def _deliver(result) -> str:
    """Do what an explain result asks -- the history mark, the private mark,
    the cards, the question -- and give its sentence.

    The marks come first, so a reply is never saved without them."""
    from ..core import private_output
    if result.from_page:
        private_output.keep_out_of_history()
    if result.sent_private:
        private_output.mark_private()
    if result.held is not None:
        import assistant.actions as _act
        from ..automation.web_intelligence import explain as ex
        from ..pending import pending_registry, try_arm
        state = _act.pending_web_snippet
        # A yes is asked for only about pieces the person can see: with no
        # card on a screen, nothing is armed and nothing needing a yes is
        # sent. Where it is still comes from the add-on (a file name is page
        # text, so the turn is kept out of history).
        if not _can_show():
            place = ex.where(result.held.places)
            if place:
                private_output.keep_out_of_history()
            return " ".join(s for s in (HELD_NOT_SHOWN, place, TURN_ON_NOTCH) if s)
        # Not while another question is open: whichever row of the pending
        # loop comes first would take this question's "yes" as its own.
        if pending_registry.any_active(exclude={state.name}):
            return CANT_ASK_NOW
        if not try_arm(state, result.held):
            return CANT_ASK_NOW
        if not _show(PIECES_TITLE, _places_card(result.held.places), SNIPPETS_CARD):
            # Lost between the check and the card: take the question back.
            from ..pending import try_clear
            try_clear(state)
            return f"{HELD_NOT_SHOWN} {TURN_ON_NOTCH}"
        # The card lives as long as the question: answered, replaced or
        # lapsed, it closes.
        state.attach_card(SNIPPETS_CARD)
        return result.reply
    if result.explanation:
        if _show("Web Intelligence: what I found",
                 result.explanation + "\n\n" + _places_card(result.places),
                 EXPLAIN_CARD):
            return result.reply
        from ..automation.web_intelligence import explain as ex
        return " ".join(s for s in (EXPLANATION_NOT_SHOWN, ex.where(result.places),
                                    TURN_ON_NOTCH) if s)
    if result.places and _show("Web Intelligence: where it is",
                               _places_card(result.places), DETAILS_CARD):
        from ..automation.web_intelligence import explain as ex
        if len(ex.locations(result.places)) > ex.REPLY_PLACES:
            return f"{result.reply} {REST_ON_CARD}"
    return result.reply


async def _run_explain(work) -> str:
    """Run one explain step under ESC, mapping the add-on's failures to their
    sentences. A stop between rounds is "Stopped.", never an error string."""
    import uuid
    from ..automation.web_intelligence import session as s
    from ..core.abort import UserAborted, abort
    from .responses import personality_say

    task_id = f"web_intelligence:{uuid.uuid4().hex[:8]}"
    abort.register_task(task_id)
    try:
        abort.raise_if_aborted()
        return _deliver(await work())
    except UserAborted:
        try:
            return personality_say("stopped", default="Stopped.")
        except Exception:
            return "Stopped."
    except s.NotWatching:
        return NO_WATCH
    except s.NotConnected:
        return NOT_CONNECTED
    except s.NoAnswer:
        return NO_ANSWER
    except s.WatchChanged:
        return WATCH_CHANGED
    except s.AddonError:
        return ADDON_ERROR
    except s.BadReply:
        return BAD_REPLY
    finally:
        abort.unregister_task(task_id)


# ─── What was sent ───────────────────────────────────────────────────────────

def sent_card(record) -> str:
    """What the model got, exactly: the question and each piece as sent,
    with whether it needed a yes."""
    import time as _time
    when = _time.strftime("%H:%M", _time.localtime(record.sent_at))
    n = len(record.pieces)
    rows = [f"Sent at {when}, with your question:\n{record.question}"]
    for i, piece in enumerate(record.pieces, 1):
        why = (f"sent after your yes ({piece.reason})" if piece.reason
               else SENT_PUBLIC)
        rows.append(f"Piece {i} of {n} -- {why}\n{piece.text}")
    rows.append("Addresses were replaced before sending. Dropping this copy "
                "can't unsend it.")
    return "\n\n".join(rows)


def _drop_sent() -> bool:
    """Drop the record of what was sent; its card closes with it."""
    from ..automation.web_intelligence import sent
    return sent.drop()


async def _show_sent() -> str:
    """Put what the last explanation sent on a private card.

    The add-on is asked about its watch first: if the watch it came from has
    ended or been replaced, that answer drops the record. If the add-on
    cannot be asked, the record is still shown -- it is the person's own,
    at this machine -- and still lapses on its time limit."""
    from ..automation.web_intelligence import sent
    from ..automation.web_intelligence import session as s
    try:
        await s.watch_state()
    except s.WebIntelError:
        pass
    record = sent.current()
    if record is None:
        return NOTHING_SENT
    if not _show("Web Intelligence: what I sent to the model", sent_card(record),
                 SENT_CARD):
        return f"{SENT_NOT_SHOWN} {TURN_ON_NOTCH}"
    return SENT_SHOWN


def _sent_dropped() -> None:
    _close(SENT_CARD)


def _register_sent_card() -> None:
    from ..automation.web_intelligence import sent
    sent.on_drop(_sent_dropped)


_register_sent_card()


async def _explain(question: str) -> str:
    from ..automation.web_intelligence import explain as ex
    # A new question replaces one still waiting for a yes.
    _drop_held()
    _close(EXPLAIN_CARD)
    return await _run_explain(lambda: ex.explain(question))




#: Question marks, in the scripts speech-to-text and keyboards produce.
_ASKED = re.compile("[?\uff1f\u00bf\u2e2e\u061f\u203d]")


async def handle_pending_web_snippet(text: str) -> "str | None":
    """Yes or no to "send what's on the private card to the model?".

    Reached only from `main.py`'s pending loop, which lets through only the
    person who armed it, in a live turn at this machine
    (`PendingState.live_only`). A yes sends what was held -- if the watch it
    came from is still the one being watched.

    Consent is the whole reply, never a word in it: the same closed sets an
    offer is answered from (`pending_handlers._OFFER_ACCEPT`), so "okay open
    youtube" is a command and "sure is cold today" is small talk. Every
    answer ends the question. Anything that is not a yes or a no sends
    nothing and returns None, so the turn goes on with its own words.
    """
    import assistant.actions as _act
    from ..automation.web_intelligence import explain as ex
    from ..pending import try_clear
    from .pending_handlers import _OFFER_ACCEPT, _OFFER_DECLINE, _answer_words

    held = _act.pending_web_snippet.payload
    if held is None:
        # Lapsed or never asked: the card of a lapsed question goes too.
        _close(SNIPPETS_CARD)
        return None

    # Read before the card closes below: a yes sends only what the person
    # could open and read now -- not pieces under a newer private card, on a
    # card they closed, or on one showing something else.
    in_front = _pieces_in_front(held)
    # Ended before anything is awaited, so a second answer finds nothing.
    try_clear(_act.pending_web_snippet)
    _close(SNIPPETS_CARD)
    words = _answer_words(text)
    if (_ASKED.search(text)
            and _answer_words(_ASKED.sub(" ", text)) in _OFFER_ACCEPT | _OFFER_DECLINE):
        # "Yes?" asks something back; it says neither yes nor no.
        logger.info("[ACTIONS] web intelligence: an answer asked as a question; nothing sent")
        return ASKED_NOT_ANSWERED
    if words in _OFFER_ACCEPT:
        if not _can_show():
            # The explanation of a piece that needed a yes is shown only on a
            # card. With none on a screen, sending would give an answer the
            # person cannot read: nothing is sent.
            logger.info("[ACTIONS] web intelligence: yes, but no card can be shown; nothing sent")
            return f"{YES_NOT_SHOWN} {TURN_ON_NOTCH}"
        if not in_front:
            logger.info("[ACTIONS] web intelligence: yes, but the pieces card was not in front; nothing sent")
            return PIECES_NOT_IN_FRONT
        logger.info("[ACTIONS] web intelligence: the person approved sending")
        return await _run_explain(lambda: ex.explain_held(held))
    if words in _OFFER_DECLINE:
        logger.info("[ACTIONS] web intelligence: the person declined sending")
        return _deliver(ex.declined(held))
    logger.info("[ACTIONS] web intelligence: not an answer; nothing sent")
    return None


# ─── Modes ───────────────────────────────────────────────────────────────────

_TOKEN_SHOWN = ("The token is on a private card in the notch, and in TENKA's "
                "console. It works only from this machine, and it lets the "
                "add-on answer my questions; it can't make me do anything.")
#: The same, when no card can be shown: the console is where it is.
_TOKEN_IN_CONSOLE = ("The token is in TENKA's console. It works only from this "
                     "machine, and it lets the add-on answer my questions; it "
                     "can't make me do anything.")


def _token_shown() -> str:
    return _TOKEN_SHOWN if _can_show() else _TOKEN_IN_CONSOLE


def _setup(*, replace: bool) -> str:
    """Show the token, minting one only when there is none or when asked to
    replace it.

    `setup` never replaces: minting disconnects an add-on that is already
    paired, and a request misheard as setup should cost nothing.
    `new_token` is the one way to replace it, the way running setup again
    replaces the browser extension's.
    """
    from ..io.api import webintel_ws
    steps = _connect_steps()
    existing = None if replace else webintel_ws.read_token()
    if existing:
        _show_token(existing)
        return (f"{steps}\n\nThis is the token you already have, so a "
                f"connected add-on stays connected. {_token_shown()} Ask for a new "
                f"Web Intelligence token to replace it.")
    try:
        token = webintel_ws.mint_token()
    except Exception as e:
        logger.warning(f"[ACTIONS] web intelligence token mint failed: {type(e).__name__}")
        return "Couldn't create the add-on's token. See logs."
    _show_token(token)
    lead = ("A new token replaces the old one, so paste it into the add-on "
            "again.\n\n" if replace else "")
    return f"{lead}{steps}\n\n{_token_shown()}"


def _connect_steps() -> str:
    """The steps to connect, starting from where this install is.

    The add-on's socket exists only while the Studio daemon serves it
    (`io/api/server.py`), and the daemon is off unless switched on. Three
    states, as `notch_control.studio_steps` tells them apart: off (switch it
    on first), on but not serving the socket (restart; the log says why), and
    serving. A port other than the default is said, since the add-on must be
    given it.
    """
    from .. import config
    from ..io.api.listeners import port_for
    from ..io.api.server import current_listeners

    try:
        port = port_for("webintel", int(config.STUDIO_API_PORT))
    except Exception:
        port = None
    try:
        listeners = current_listeners()
        serving = listeners is not None and "webintel" in listeners.tasks
    except Exception:
        serving = False
    steps = _INSTALL_STEPS
    if port is not None and port != _DEFAULT_ADDON_PORT:
        steps += (f"\n3. On the add-on's page, set TENKA's port to {port}.")
    if serving:
        return steps
    if not config.STUDIO_API_ENABLED:
        return f"{STUDIO_OFF}\n{steps}"
    return f"{SOCKET_NOT_RUNNING}\n\n{steps}"


#: The port the add-on dials unless told otherwise (its `DEFAULT_PORT`).
_DEFAULT_ADDON_PORT = 8791


async def _answer(mode: str) -> str:
    from ..automation.web_intelligence import session as s

    try:
        if mode == "status":
            watch = await s.watch_state()
            if watch["state"] != "idle":
                _show("What the add-on is watching",
                      "\n".join(_card_head(watch)), STATUS_CARD)
            return status_reply(watch)

        if mode == "stop":
            # Whatever was waiting for a yes, and the record of what was
            # sent, belong to the watch being stopped: dropped first, whether
            # or not the add-on answers.
            _drop_held()
            _drop_sent()
            if (await s.watch_state())["state"] == "idle":
                return "Nothing was being watched."
            await s.stop_watch()
            _close(DETAILS_CARD)
            _close(STATUS_CARD)
            return "Stopped. The add-on dropped what it recorded."

        reader = s.failures if mode == "failures" else s.request_list
        watch, listing = await s.while_watching(reader)
        if listing is None:
            return NO_WATCH
        if mode == "failures":
            shown = _show("Failed requests", failures_card(watch, listing))
            return _card_or_not(failures_reply(watch, listing), shown)
        shown = _show("Recorded requests", requests_card(watch, listing))
        return _card_or_not(requests_reply(watch, listing), shown)

    except s.NotConnected:
        return NOT_CONNECTED
    except s.NoAnswer:
        return NO_ANSWER
    except s.WatchChanged:
        return WATCH_CHANGED
    except s.AddonError:
        return ADDON_ERROR
    except s.BadReply:
        return BAD_REPLY


@tool_registry.decorator("web_intelligence")
async def handle_web_intelligence(
    params: dict, llm_response: str = "", bridge=None, **kwargs
) -> str:
    """Answers questions about one browser tab the person chose to watch.

    params: {"mode": "setup" | "new_token" | "status" | "failures"
                     | "requests" | "stop" | "undo" | "explain" | "sent"
                     | "forget_sent",
             "question"?: str}

    `question` is for `explain`. The person's own words are used when the
    dispatch carries them (`llm_response`, the transcription), and the
    classifier's `question` only when it does not.
    """
    raw = params.get("mode") if isinstance(params, dict) else None
    mode = raw.strip().lower() if isinstance(raw, str) and raw.strip() else "status"
    if bridge:
        await bridge.send_thought("thinking")

    # "Why does X happen? use web intelligence" is classified as setup: the
    # sentence names the feature. A question is answered, not given steps.
    if mode == "setup" and params.get("question"):
        from ..automation.web_intelligence import route
        if route.asks(_question(params, llm_response)):
            mode = "explain"

    if mode not in MODES:
        msg = UNKNOWN_MODE
    elif mode in ("setup", "new_token"):
        msg = _setup(replace=mode == "new_token")
    elif mode == "undo":
        msg = NOTHING_TO_UNDO
    elif mode == "explain":
        msg = await _explain(_question(params, llm_response))
    elif mode == "sent":
        msg = await _show_sent()
    elif mode == "forget_sent":
        msg = SENT_FORGOTTEN if _drop_sent() else NOTHING_TO_FORGET
    else:
        msg = await _answer(mode)

    logger.info(f"[ACTIONS] web_intelligence mode={mode if mode in MODES else 'other'}")
    if bridge:
        await bridge.send_thought("done", msg)
    return msg
