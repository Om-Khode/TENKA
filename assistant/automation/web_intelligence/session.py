"""session.py — ask the Web Intelligence add-on, and check what it says.

The add-on is the only source of truth about the watched tab, and it is asked
every time: nothing here is cached, so a question after the add-on went away
is answered "not connected", never from what it said before.

**Every string in a reply came from a web page or its server.** URLs, header
values, error words and host names are untrusted text: each is checked against
the shape it must have, and what fails the check is replaced or dropped, never
passed on. What this module returns is for showing the person. It is not for a
model, and not for a log: the URLs are redacted by the add-on, which takes out
what can carry a secret, and that is not the same as taking out what says who
the person is or what they were doing.

**Timeouts are per call.** `search`, which is the next thing to ask here, can
take eight seconds or more; a shared short default would be inherited by it.

Layering: `automation/` may read `io/api/`'s connection registry, the way the
browser tier reads Drover's. It may not import `actions/`.
"""
from __future__ import annotations

import logging
import math
import re
import unicodedata
from typing import Awaitable, Callable

from ...core import webintel_protocol as proto
from . import sent

logger = logging.getLogger("automation.web_intelligence")

# ─── Timeouts, one per call ──────────────────────────────────────────────────

#: The add-on answers `watch.status` within two seconds or its socket is
#: dropped (`webintel_ws.evict_if_dead`). Five leaves room for a slow page read.
STATUS_TIMEOUT_S = 5.0
#: Stopping drops the data at once; giving the access back is not waited for.
STOP_TIMEOUT_S = 5.0
#: A reply of up to 1 MB built from thousands of records.
LIST_TIMEOUT_S = 20.0


# ─── What can go wrong, as types ─────────────────────────────────────────────

class WebIntelError(Exception):
    """The add-on could not give an answer that may be used."""


class NotConnected(WebIntelError):
    """No add-on is connected, or it went away during the call."""


class NoAnswer(WebIntelError):
    """The add-on did not answer in time."""


class AddonError(WebIntelError):
    """The add-on answered with an error. Its message is not kept: the add-on
    builds it from whatever was thrown, which can quote the page."""

    def __init__(self, code: int) -> None:
        super().__init__(f"the add-on answered error {code}")
        self.code = code


class BadReply(WebIntelError):
    """The reply did not have the shape the protocol promises."""


class WatchChanged(WebIntelError):
    """The watch ended or was replaced while it was being read."""


class NotWatching(WebIntelError):
    """Nothing is being watched, so there is nothing to search."""


# ─── Checking values from a page ─────────────────────────────────────────────

WATCH_STATES = frozenset({"idle", "recording", "held"})

#: `webRequest.ResourceType` values the browser reports. Anything else is "other".
REQUEST_TYPES = frozenset({
    "main_frame", "sub_frame", "stylesheet", "script", "image", "font",
    "object", "xmlhttprequest", "ping", "csp_report", "media", "websocket",
    "web_manifest", "speculative", "beacon", "imageset", "xslt", "xml_dtd",
    "json", "other",
})

#: The response headers worth showing beside a failure. The add-on keeps a
#: longer list (spec 6.7); these are the ones that say why something failed.
SHOWN_HEADERS = ("location", "retry-after", "www-authenticate", "content-type")

MAX_URL = 2000
MAX_HEADER = 200
#: Host names shown. Beyond this they are counted, not listed.
MAX_HOSTS = 100

# The add-on's own host grammar (`hosts.js`), checked again on this side.
_HOST_NAME = re.compile(r"(?:[a-z0-9_-]{1,63}\.)*[a-z0-9_-]{1,63}\.?")
_HOST_V6 = re.compile(r"\[[0-9a-f:.]+\]")
# The browser reports a code; the add-on passes only this shape (`capture.js`).
_ERROR = re.compile(r"[\w .:-]{1,100}", re.ASCII)
_METHOD = re.compile(r"[A-Z]{1,16}")


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def clean_text(value: object, limit: int) -> "str | None":
    """`value` as plain text of at most `limit` characters, or `None`.

    Control, format (direction marks included), private-use, unassigned and
    surrogate characters, and line and paragraph separators, become `?`: shown
    as they are they can reorder or hide what is around them.
    """
    if not isinstance(value, str):
        return None
    cut = value[:limit]
    shown = "".join(
        "?" if unicodedata.category(ch)[0] == "C" or ch in "\u2028\u2029" else ch
        for ch in cut
    )
    return shown + ("…" if len(value) > limit else "")


def clean_host(value: object) -> "str | None":
    """A host name or bracketed IPv6 address, or `None`."""
    if not isinstance(value, str) or not value or len(value) > 253:
        return None
    if _HOST_NAME.fullmatch(value) or _HOST_V6.fullmatch(value):
        return value
    return None


def clean_type(value: object) -> str:
    return value if isinstance(value, str) and value in REQUEST_TYPES else "other"


def clean_status(value: object) -> "int | None":
    return value if _is_int(value) and 100 <= value <= 599 else None


def clean_error(value: object) -> "str | None":
    """The browser's error code, `"network error"` for anything else that is set,
    `None` when there was no error."""
    if value is None:
        return None
    if isinstance(value, str) and _ERROR.fullmatch(value):
        return value
    return "network error"


def clean_method(value: object) -> str:
    return value if isinstance(value, str) and _METHOD.fullmatch(value) else "other"


def clean_count(value: object) -> int:
    return value if _is_int(value) and value >= 0 else 0


def _hosts(value: object) -> "tuple[tuple[str, ...], int]":
    """The hosts that may be shown, and how many others there were.

    The second number counts every entry not shown -- unreadable, or past
    `MAX_HOSTS` -- so the two together are the add-on's real total and a
    spoken count is never capped into a wrong one.
    """
    if not isinstance(value, list):
        return (), 0
    kept = [h for h in (clean_host(v) for v in value[:MAX_HOSTS]) if h]
    return tuple(kept), len(value) - len(kept)


def _watch(raw: dict) -> dict:
    state = raw.get("state")
    # Text first: a list or a dict cannot be looked up in a set, and would
    # raise here instead of being refused.
    if not isinstance(state, str) or state not in WATCH_STATES:
        raise BadReply("watch state")
    granted, _ = _hosts(raw.get("grantedHosts"))
    missed, unshown = _hosts(raw.get("missedHosts"))
    started = raw.get("startedAt")
    if not (isinstance(started, (int, float)) and not isinstance(started, bool)
            and math.isfinite(started) and started >= 0):
        started = None
    return {
        "state": state,
        "page_url": clean_text(raw.get("pageUrl"), MAX_URL),
        "started_at": started,
        "granted_hosts": granted,
        "missed_hosts": missed,
        "unshown_hosts": unshown,
    }


class Listing(list):
    """Records as checked, oldest first, plus what the reply left out.

    A list, so it is what `failures()` and `request_list()` promise; the counts
    ride along because an answer that drops them reads as complete when it is
    not.
    """

    def __init__(self, items=(), *, omitted: int = 0, unreadable: int = 0):
        super().__init__(items)
        #: Left out by the add-on to keep one reply under 1 MB.
        self.omitted = omitted
        #: Sent, but not in a shape this side can use.
        self.unreadable = unreadable


def _headers(value: object) -> dict:
    if not isinstance(value, dict):
        return {}
    shown = {}
    for name in SHOWN_HEADERS:
        text = clean_text(value.get(name), MAX_HEADER)
        if text:
            shown[name] = text
    return shown


def _request(raw: dict) -> dict:
    return {
        "url": clean_text(raw.get("url"), MAX_URL) or "[unreadable url]",
        "type": clean_type(raw.get("type")),
        "status": clean_status(raw.get("status")),
        "from_cache": raw.get("fromCache") is True,
        "bytes": raw.get("bytes") if _is_int(raw.get("bytes")) and raw["bytes"] >= 0 else None,
        "searchable": raw.get("searchable") is True,
    }


def _failure(raw: dict) -> dict:
    return {
        "url": clean_text(raw.get("url"), MAX_URL) or "[unreadable url]",
        "type": clean_type(raw.get("type")),
        "method": clean_method(raw.get("method")),
        "status": clean_status(raw.get("status")),
        "error": clean_error(raw.get("error")),
        "headers": _headers(raw.get("headers")),
    }


def _listing(raw: dict, key: str, shape: Callable[[dict], dict]) -> Listing:
    items = raw.get(key)
    if not isinstance(items, list):
        raise BadReply(key)
    kept = [shape(item) for item in items if isinstance(item, dict)]
    return Listing(kept, omitted=clean_count(raw.get("omitted")),
                   unreadable=len(items) - len(kept))


# ─── Asking ──────────────────────────────────────────────────────────────────

async def _call(method: str, timeout: float,
                params: "dict | None" = None) -> dict:
    """One call on the live connection. Never a cached answer."""
    from ...io.api.webintel_ws import (
        DroverCallError, DroverDisconnected, current_connection,
    )

    conn = current_connection()
    if conn is None:
        raise NotConnected()
    try:
        result = await conn.call(method, params or {}, timeout=timeout)
    except DroverCallError as e:
        code = e.code if _is_int(e.code) else proto.Err.INTERNAL
        # The code only. The message is built by the add-on from whatever was
        # thrown, and that can quote the page.
        logger.info(f"[WEBINTEL] {method} answered with error code {code}")
        raise AddonError(code) from None
    except DroverDisconnected:
        raise NotConnected() from None
    except TimeoutError:
        logger.info(f"[WEBINTEL] {method} did not answer within {timeout}s")
        raise NoAnswer() from None
    if not isinstance(result, dict):
        raise BadReply(method)
    return result


def _seen(watch: dict) -> dict:
    """Every answer about the watch passes here: a record of what was sent
    from a watch that ended or was replaced goes with it (`sent.py`)."""
    sent.note_watch(watch["state"], watch["started_at"])
    return watch


async def watch_state() -> dict:
    """What the add-on is watching: `state` (`idle`, `recording`, `held`),
    `page_url`, `started_at`, `granted_hosts`, `missed_hosts` and
    `unshown_hosts` (missed hosts not named: unreadable, or past the cap)."""
    return _seen(_watch(await _call(proto.Rpc.WATCH_STATUS, STATUS_TIMEOUT_S)))


async def stop_watch() -> dict:
    """Stop the watch. The add-on drops what it recorded before answering."""
    return _seen(_watch(await _call(proto.Rpc.WATCH_STOP, STOP_TIMEOUT_S)))


async def failures() -> Listing:
    """The failed requests: status 400 or higher, or a network error."""
    return _listing(await _call(proto.Rpc.REQUESTS_FAILURES, LIST_TIMEOUT_S),
                    "failures", _failure)


async def request_list() -> Listing:
    """Every request recorded."""
    return _listing(await _call(proto.Rpc.REQUESTS_LIST, LIST_TIMEOUT_S),
                    "requests", _request)


# ─── Searching the recorded files ────────────────────────────────────────────

#: The add-on's own limits (`search.js` `TERMS`), checked here first so a bad
#: call is never made: it would answer error 1010.
TERMS_MAX = 8
TERM_MIN = 3
TERM_MAX = 80
#: Up to ten files are fetched again side by side for the public check, each
#: allowed eight seconds, after the search itself.
SEARCH_TIMEOUT_S = 45.0
#: Wider than the add-on's own (snippet 400, plus 200 each side), so an answer
#: that is longer than promised is refused rather than cut.
MAX_SNIPPET = 1000
MAX_SCAN = 2000
MAX_FILE_NAME = 200
#: What the add-on counts as recorded and not searched (`search.js`
#: `noneSkipped`): over the copy limit for one response, over the watch's own
#: total (`watchFull`), binary, not UTF-8, and not all arrived.
SKIP_KINDS = ("tooLarge", "watchFull", "binary", "notText", "unfinished")
#: Why the add-on says a file is not public (`public_check.js`
#: `NOT_PUBLIC_REASONS`). Anything else is shown as "not public" and nothing
#: more. Kept in step with the add-on: `tests/test_web_intelligence_reasons.py`
#: here, `test/reasons.test.mjs` and its mirror `test/tenka_reasons.mjs` there.
PUBLIC_REASONS = frozenset({
    "address not kept in full", "not a script or stylesheet",
    "no copy of it is held", "not a web address", "address has user info",
    "address has a query", "address has a long part",
    "address has a value in it", "local or private host",
    "loaded from a local or private address", "differs when fetched again",
    "the watch has ended", "host could not be resolved",
    "could not be fetched again",
})


def clean_code(value: object, limit: int) -> "str | None":
    """`value` as text of at most `limit` characters, or `None` if it is not
    text or is longer. Like `clean_text`, but line breaks and tabs stay, since
    this is code someone reads, and nothing is cut: a piece of a file that was
    cut short is not the piece that was checked."""
    if not isinstance(value, str) or len(value) > limit:
        return None
    return "".join(
        ch if ch in "\n\t" else
        "?" if unicodedata.category(ch)[0] == "C" or ch in "\u2028\u2029" else ch
        for ch in value
    )


def valid_terms(terms: object) -> bool:
    """Would the add-on accept these search terms?"""
    return (isinstance(terms, (list, tuple)) and 1 <= len(terms) <= TERMS_MAX
            and all(isinstance(t, str) and TERM_MIN <= len(t) <= TERM_MAX
                    for t in terms))


class SearchReply:
    """What a search found, as checked.

    `watching` False means the watch ended or never was: never "nothing found".
    """

    def __init__(self, *, watching: bool, results: "tuple[dict, ...]" = (),
                 truncated: bool = False, skipped: "dict | None" = None,
                 unreadable: int = 0) -> None:
        self.watching = watching
        self.results = results
        self.truncated = truncated
        self.skipped = skipped or {k: 0 for k in SKIP_KINDS}
        self.unreadable = unreadable

    @property
    def not_searched(self) -> int:
        return sum(self.skipped.values())


def _positive(value: object) -> "int | None":
    return value if _is_int(value) and value >= 1 else None


def _search_result(raw: object) -> "dict | None":
    """One place the add-on found, or `None` if any part of it is not the
    shape promised. A result without a line cannot be cited, and one whose
    text is not what was checked cannot be shown."""
    if not isinstance(raw, dict):
        return None
    line, column = _positive(raw.get("line")), _positive(raw.get("column"))
    snippet = clean_code(raw.get("snippet"), MAX_SNIPPET)
    if line is None or column is None or not snippet:
        return None
    reason = raw.get("reason")
    return {
        "file_name": clean_text(raw.get("fileName"), MAX_FILE_NAME),
        "type": clean_type(raw.get("type")),
        "line": line,
        "column": column,
        "snippet": snippet,
        # Kept as sent, unless it is not text: the secret check reads it, and
        # a window that was changed on the way is not the window around the
        # piece. `None` means it could not be checked.
        "scan_window": (raw["scanWindow"] if isinstance(raw.get("scanWindow"), str)
                        and len(raw["scanWindow"]) <= MAX_SCAN else None),
        "raw_snippet": raw.get("snippet"),
        "public": raw.get("public") is True,
        # Text first, for the reason `_watch` checks its state so: one result
        # whose reason is a list must not end the whole search.
        "reason": (reason if isinstance(reason, str) and reason in PUBLIC_REASONS
                   else None),
    }


def _search_reply(raw: dict) -> SearchReply:
    if raw.get("watching") is not True:
        if raw.get("watching") is False:
            return SearchReply(watching=False)
        raise BadReply("search watching")
    items = raw.get("results")
    if not isinstance(items, list):
        raise BadReply("search results")
    kept = [r for r in (_search_result(i) for i in items) if r is not None]
    skipped_raw = raw.get("skipped") if isinstance(raw.get("skipped"), dict) else {}
    return SearchReply(
        watching=True, results=tuple(kept),
        truncated=raw.get("truncated") is True,
        skipped={k: clean_count(skipped_raw.get(k)) for k in SKIP_KINDS},
        unreadable=len(items) - len(kept))


async def search(terms: "list[str] | tuple[str, ...]") -> SearchReply:
    """The places in the recorded files where `terms` are. Whole files and
    addresses stay in the add-on; a result is a file name, a line, a short
    piece of text and a wider window around it for the secret check."""
    if not valid_terms(terms):
        raise ValueError("search terms the add-on would refuse")
    return _search_reply(await _call(proto.Rpc.SEARCH, SEARCH_TIMEOUT_S,
                                     {"terms": list(terms)}))


async def while_watching(
    read: Callable[[], Awaitable[Listing]],
) -> "tuple[dict, Listing | None]":
    """`read()` between two looks at the watch, so the answer belongs to one.

    Returns the watch as it was after the read, and the listing -- or `None`
    when nothing is watched, which the add-on would otherwise answer with an
    empty list that reads as "nothing failed". Raises `WatchChanged` if the
    watch ended or was replaced during the read.
    """
    before = await watch_state()
    if before["state"] == "idle":
        return before, None
    listing = await read()
    after = await watch_state()
    # The start time is the watch's identity. One that did not parse cannot
    # show the watch was not replaced, so it counts as changed rather than
    # as two equal `None`s.
    if (after["state"] == "idle" or before["started_at"] is None
            or after["started_at"] != before["started_at"]):
        raise WatchChanged()
    return after, listing
