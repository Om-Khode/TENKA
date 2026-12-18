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
- **The private card** in the notch, and the console, carry the details: the
  redacted URLs, the hosts that were not allowed, the error codes. Those are
  the person's to read and are never logged.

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
  `explain`  — not built yet; says so.
"""

import logging
from collections import Counter

from .registry import tool_registry

logger = logging.getLogger("actions")

MODES = ("setup", "new_token", "status", "failures", "requests", "stop", "undo",
         "explain")

#: One card per answer, so checking the watch does not replace a list of
#: failures the person is still reading.
DETAILS_CARD = "webintel_details"
STATUS_CARD = "webintel_status"
TOKEN_CARD = "webintel_token"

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
NOT_BUILT = ("I can't explain how a page works yet; that part isn't built. I "
             "can list its requests, or the ones that failed.")
UNKNOWN_MODE = ("I can set up Web Intelligence, check the watch, list the "
                "requests or the failed ones, or stop watching.")
SEE_CARD = "The list is on a private card in the notch."

_INSTALL_STEPS = (
    "1. In your browser, press the TENKA Web Intelligence toolbar button.\n"
    "2. Paste the token and press Connect."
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


def _show(title: str, body: str, card_id: str = DETAILS_CARD) -> None:
    """Details to the person only: the notch's private card and the console.
    Never a log line -- the body holds what the page's addresses say."""
    if not body:
        return
    print(f"\n  {title}\n{body}\n")
    try:
        from ..io.ui_bus import ui_bus
        ui_bus.secret(card_id, "web_intelligence", title, body, [])
    except Exception as e:
        logger.warning(f"[ACTIONS] web intelligence card not shown: {type(e).__name__}")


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


# ─── Modes ───────────────────────────────────────────────────────────────────

_TOKEN_SHOWN = ("The token is on a private card in the notch, and in TENKA's "
                "console. It works only from this machine, and it lets the "
                "add-on answer my questions; it can't make me do anything.")


def _setup(*, replace: bool) -> str:
    """Show the token, minting one only when there is none or when asked to
    replace it.

    `setup` never replaces: minting disconnects an add-on that is already
    paired, and a request misheard as setup should cost nothing.
    `new_token` is the one way to replace it, the way running setup again
    replaces the browser extension's.
    """
    from ..io.api import webintel_ws
    existing = None if replace else webintel_ws.read_token()
    if existing:
        _show_token(existing)
        return (f"{_INSTALL_STEPS}\n\nThis is the token you already have, so a "
                f"connected add-on stays connected. {_TOKEN_SHOWN} Ask for a new "
                f"Web Intelligence token to replace it.")
    try:
        token = webintel_ws.mint_token()
    except Exception as e:
        logger.warning(f"[ACTIONS] web intelligence token mint failed: {type(e).__name__}")
        return "Couldn't create the add-on's token. See logs."
    _show_token(token)
    lead = ("A new token replaces the old one, so paste it into the add-on "
            "again.\n\n" if replace else "")
    return f"{lead}{_INSTALL_STEPS}\n\n{_TOKEN_SHOWN}"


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
            _show("Failed requests", failures_card(watch, listing))
            return failures_reply(watch, listing)
        _show("Recorded requests", requests_card(watch, listing))
        return requests_reply(watch, listing)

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
                     | "requests" | "stop" | "undo" | "explain",
             "question"?: str}

    `question` is for `explain`, which is not built yet, and is not read.
    """
    raw = params.get("mode") if isinstance(params, dict) else None
    mode = raw.strip().lower() if isinstance(raw, str) and raw.strip() else "status"
    if bridge:
        await bridge.send_thought("thinking")

    if mode not in MODES:
        msg = UNKNOWN_MODE
    elif mode in ("setup", "new_token"):
        msg = _setup(replace=mode == "new_token")
    elif mode == "undo":
        msg = NOTHING_TO_UNDO
    elif mode == "explain":
        msg = NOT_BUILT
    else:
        msg = await _answer(mode)

    logger.info(f"[ACTIONS] web_intelligence mode={mode if mode in MODES else 'other'}")
    if bridge:
        await bridge.send_thought("done", msg)
    return msg
