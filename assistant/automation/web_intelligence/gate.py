"""gate.py — what of a search result may reach a model, and what needs a yes.

This is the one place page content leaves the PC, so every rule here decides
in the direction of asking:

- A piece of a file is sent without asking only if the add-on found the file
  **public** (`public_check.js`: a script or stylesheet, at an ordinary public
  address, byte-identical when fetched again with no cookies) **and** the
  strict secret check leaves the whole window around the piece unchanged. The
  window is wider than the piece, so a key just outside what would be shown is
  still found.
- Anything that cannot be checked -- no window, or a piece that is not inside
  its own window -- counts as needing a yes.
- A file name the secret check would change is withheld: from the model and
  from the reply. A name is part of an address, and an address is never sent.
- Addresses inside the text are replaced before anything is sent, public or
  not. The model gets a file name, never where the file came from.

The secret check is a backstop that can miss things, not a guarantee (design
6.1). The person's yes is the control.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from ...core.redact import redact_secrets_strict

#: Said in place of an address, inside anything sent to a model.
ADDRESS = "[address]"

# An address in text. Generic grammar, never a site.
#
# **Public pieces reach a model with no yes, so this is their only control.**
# Every shape the scrub of e10bdb6 replaced is still replaced, except two code
# shapes left alone on purpose (below); `tests/test_web_intelligence_gate.py`
# compares the two over a corpus to hold that. Caught:
#   - a scheme (`https://...`, `wss://...`, `http://[::1]/x`) or `www.`;
#   - a host after `//`, as code writes a same-protocol link;
#   - any of these, or a path, with its slashes escaped the way JSON writes
#     them (`https:\/\/x.io\/p`, `"\/api\/v2"`);
#   - a dotted host followed by a path that starts with a letter, or by a
#     port (`api.example.com/v1`, `printer.local:631`), in any case;
#   - a dotless host with a port and a path (`localhost:8080/api`), where it
#     starts text, a word, a string or an argument -- not after `{` or `,`,
#     where minified code writes `{w:100/e}`; with no path, only `localhost`
#     or a whole quoted string (`"devbox:9000"`);
#   - an IPv4 address with a port or a path; a bracketed IPv6 address with a
#     port or a path;
#   - a bare dotted name ending in one of a few generic top-level domains;
#   - a quoted string that is a path from the site's root (`"/api/v2/orders"`,
#     `'/login?next=1'`) -- not `./` or `../`, which is how code names its own
#     modules.
# Left alone on purpose, though e10bdb6 replaced them:
#   - one dot, a last label all in capitals, then a slash: a constant divided
#     by something (`Math.PI/scale`). A host written that way passes too;
#   - right after `?`, one dot, a port and no path: a ternary's value
#     (`a?cfg.timeout:30`). A host written that way passes too.
# What still passes is listed in the gate tests
# (`test_what_the_address_scrub_still_lets_through`).
_SL = r"\\?/"                       # a slash, or one JSON escaped
_HOST = r"(?:[a-z0-9](?:[a-z0-9\-]*[a-z0-9])?\.)+[a-z]{2,24}"
_TLDS = r"(?:com|net|org|edu|gov)"
_TAIL = r"[^\s\"'`<>)\]]*"
# Bracketed IPv6, with a zone id as a URL writes it (`[fe80::1%25eth0]`).
_V6 = r"\[[0-9a-f]*:[0-9a-f:.]*(?:%(?:25)?[\w.\-]+)?\]"
# The two shapes above, as lookaheads at the start of a dotted host.
_CONSTANT = rf"(?!(?-i:[A-Za-z][A-Za-z0-9]*\.[A-Z]{{2,24}}){_SL})"
_TERNARY = r"(?!(?<=\?)[a-z0-9\-]+\.[a-z]{2,24}:\d{2,5}(?![\w.:/\\]))"
_URL = re.compile(
    rf"(?:\b[a-z][a-z0-9+.\-]*:{_SL}{_SL}(?:{_V6})?[^\s\"'`<>)\]]*"
    r"|\bwww\.[^\s\"'`<>)\]]+"
    # The e10bdb6 same-protocol link, and its JSON-escaped form beside it.
    # Alternation takes the first that matches, not the longest, so both end
    # in the same tail: where both start, the first reads as far as the
    # second would (`//host\/path` goes whole, not just its host).
    # The tail may also start at `?`, `#` or `@`: a query, a fragment or a user
    # part straight after the host (`\/\/www.shop.io?token=S`) goes whole.
    rf"|(?<![:\w/])//[a-z0-9\-]+(?:\.[a-z0-9\-]+)+(?:(?:{_SL}|[:?#@]){_TAIL})?"
    rf"|(?<![:\w/]){_SL}{_SL}[a-z0-9\-]+(?:\.[a-z0-9\-]+)+(?:(?:{_SL}|[:?#@]){_TAIL})?"
    rf"|(?<![\w.@/]){_CONSTANT}{_TERNARY}{_HOST}"
    rf"(?:{_SL}[a-z_~%]{_TAIL}|:\d{{2,5}}\b{_TAIL})"
    rf"|(?<![^\s\"'`(=])[a-z][a-z0-9\-]*:\d{{2,5}}{_SL}{_TAIL}"
    r"|\blocalhost:\d{2,5}\b"
    r"""|(?<=["'`])[a-z][a-z0-9\-]*:\d{2,5}(?=["'`])"""
    rf"|(?<![\w.])(?:\d{{1,3}}\.){{3}}\d{{1,3}}(?::\d{{2,5}}\b|{_SL}){_TAIL}"
    rf"|{_V6}(?::\d{{2,5}}\b|{_SL}){_TAIL}"
    rf"|(?<![\w.@/])(?:[a-z0-9\-]+\.)+{_TLDS}\b(?![.\w(])"
    r")",
    re.IGNORECASE)

# A quoted path from the site's root, its slashes plain or JSON escaped. The
# quotes are kept.
_ROOT_PATH = re.compile(
    r"""(["'`])(?:/(?![/.])|\\/(?!\\?/|\.))(?=[^"'`\s]*[a-z0-9])[^"'`\s]*\1""",
    re.IGNORECASE)

# What a file name may be, to be said and shown: short, no spaces, no address.
_NAME = re.compile(r"[\w.\-+@~/]{1,80}")


def without_addresses(text: str) -> str:
    """`text` with every address replaced by `ADDRESS`."""
    text = _URL.sub(ADDRESS, text)
    return _ROOT_PATH.sub(lambda m: m.group(1) + ADDRESS + m.group(1), text)


def has_address(text: str) -> bool:
    return bool(_URL.search(text) or _ROOT_PATH.search(text))


# ─── The decision ────────────────────────────────────────────────────────────

NOT_PUBLIC = "the file isn't public"
MAY_HOLD_SECRET = "there may be a secret near it"
NOT_CHECKABLE = "it couldn't be checked for secrets"


def needs_approval(result: dict) -> "str | None":
    """Why this result may not reach a model without a yes, or `None` when it
    may: `public` is true and the strict secret check leaves `scanWindow`
    (and the piece itself) unchanged.

    Reads the add-on's field names (`public`, `snippet`, `scanWindow`) or the
    checked ones `session.search` produces (`public`, `raw_snippet`,
    `scan_window`), so the rule is the same whichever is handed in.
    """
    reasons = []
    if result.get("public") is not True:
        reasons.append(NOT_PUBLIC)
    window = result.get("scan_window", result.get("scanWindow"))
    piece = result.get("raw_snippet", result.get("snippet"))
    if not isinstance(window, str) or not isinstance(piece, str) or piece not in window:
        reasons.append(NOT_CHECKABLE)
    elif redact_secrets_strict(window) != window or redact_secrets_strict(piece) != piece:
        reasons.append(MAY_HOLD_SECRET)
    return "; ".join(reasons) or None


def shown_name(name: object) -> "str | None":
    """A file name fit to send and to say, or `None` when it is withheld:
    not plain, too long, an address, or changed by the secret check."""
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        return None
    if has_address(name) or "//" in name:
        return None
    if redact_secrets_strict(name) != name:
        return None
    return name


@dataclass(frozen=True)
class Place:
    """One place a search found, as it may be used.

    `name` is `None` when the file name is withheld. `reason` is `None` only
    when the piece may go to a model without asking. `snippet` is the piece
    as shown on a card: control characters made visible, nothing removed.
    """

    name: "str | None"
    line: int
    column: int
    snippet: str
    reason: "str | None"

    @property
    def needs_yes(self) -> bool:
        return self.reason is not None


def place(result: dict) -> Place:
    """Judge one checked search result (`session.search`)."""
    return Place(
        name=shown_name(result.get("file_name")),
        line=result["line"],
        column=result["column"],
        snippet=result["snippet"],
        reason=needs_approval(result),
    )


def for_model(p: Place) -> str:
    """What the model is given for one place: a file name (or nothing) and the
    piece, with every address replaced."""
    head = f"file: {p.name}" if p.name else "file: (name withheld)"
    return f"{head}, line {p.line}\n{without_addresses(p.snippet)}"
