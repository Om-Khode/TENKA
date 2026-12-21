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
from collections.abc import Iterator
from dataclasses import dataclass

from ...core.redact import redact_secrets_strict

#: Said in place of an address, inside anything sent to a model.
ADDRESS = "[address]"

# An address in text. Generic grammar, never a site.
#
# **Public pieces reach a model with no yes, so this is their only control.**
#
# **The scrub is a union, never an alternation.** Each pattern below runs on
# its own over the whole text; every span any of them matches is replaced,
# overlapping spans merged and replaced once. One alternation took the first
# branch that matched at a place, not the longest, so a new branch could hide
# what a later one would have taken -- four review rounds in a row. Now adding
# a pattern can only remove more. The scrub of e10bdb6 is one of the patterns,
# verbatim, so everything it replaced is still replaced, except two code shapes
# left alone on purpose (below), exempted from that one pattern's own matches
# and nowhere else. `tests/test_web_intelligence_gate.py` holds every earlier
# round as a floor. Caught:
#   - a scheme (`https://...`, `wss://...`, `http://[::1]/x`) or `www.`;
#   - a host after `//`, as code writes a same-protocol link, with all that
#     follows it up to a space, quote, bracket or `<`/`>`;
#   - any of these, or a path, with its slashes escaped the way JSON writes
#     them (`https:\/\/x.io\/p`, `"\/api\/v2"`);
#   - a dotted host followed by a path that starts with a letter, or by a
#     port (`api.example.com/v1`, `printer.local:631`), in any case;
#   - a dotted host followed by any path, a digit first too, where a string
#     or an attribute value starts (`"api.example.io/2.0/users"`,
#     `src="cdn.example.io/3.6.0/lib.js"`, `href=git.corp.internal/1234`);
#   - a host under a top-level domain in punycode (`xn--p1ai`), anywhere;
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
#   - one dot, a last label all in capitals, a slash and one plain name: a
#     constant divided by something (`Math.PI/scale`). A host written that
#     way passes too;
#   - right after `?`, one dot, a port: a ternary's value
#     (`a?cfg.timeout:30`). A host written that way passes too.
#   Either only with nothing address-like after it (see `_CODE_END`):
#   `EVIL.IO/users/S` and `?db.internal:5432#pw=S` are replaced.
# An address another pattern finds inside such a span is still replaced.
# What still passes is listed in the gate tests
# (`test_what_the_address_scrub_still_lets_through`).
_SL = r"\\?/"                       # a slash, or one JSON escaped
_HOST = r"(?:[a-z0-9](?:[a-z0-9\-]*[a-z0-9])?\.)+[a-z]{2,24}"
_TLDS = r"(?:com|net|org|edu|gov)"
_TAIL = r"[^\s\"'`<>)\]]*"
# Bracketed IPv6, with a zone id as a URL writes it (`[fe80::1%25eth0]`).
_V6 = r"\[[0-9a-f]*:[0-9a-f:.]*(?:%(?:25)?[\w.\-]+)?\]"
# The two shapes above, as they look from the start of a dotted host. Each is
# exempt only when nothing address-like follows it: the end of the text, a
# space, or `;`, `)`, `}`, `]`.
_CODE_END = r"(?=$|[\s;)}\]])"
_CONSTANT_AT = (rf"(?-i:[A-Za-z][A-Za-z0-9]*\.[A-Z]{{2,24}}){_SL}"
                rf"[a-z_$][\w$]*{_CODE_END}")
_TERNARY_AT = rf"(?<=\?)[a-z0-9\-]+\.[a-z]{{2,24}}:\d{{2,5}}{_CODE_END}"
# Where a string or an attribute value starts: a quote, or an attribute or a
# CSS function that holds an address. Each a fixed-width look-behind.
_VALUE_AT = (r"(?:(?<=[\"'`])|(?<=\bsrc=)|(?<=\bhref=)|(?<=\baction=)"
             r"|(?<=\bposter=)|(?<=\bsrcset=)|(?<=\burl\())")


def _p(pattern: str) -> "re.Pattern[str]":
    return re.compile(pattern, re.IGNORECASE)


#: Each runs on its own; the scrub is the union of their spans.
#:
#: Time: linear on everything tried, but for one shape. A dotted host may
#: start right after `-`, as e10bdb6's did, so a run like `-a.-a.-a...` with
#: no host in it is read again from every `-`: quadratic, about 13 ms at
#: 1,000 characters and 0.2 s at 4,000. What is scrubbed is bounded far below
#: that: a piece is at most `session.MAX_SNIPPET` (1,000), and the rest are a
#: question, search words, a model's sentences and file names.
#: `tests/test_web_intelligence_gate.py` times every shape found.
#:
#: A pattern's match is cut short by a stop character (`_STOP`), and only an
#: IPv6 address's `]` is ever taken inside one; `_TAKES_STOP` names the
#: patterns that may. That is what decides where the next search resumes
#: (`_every_match`).
_PATTERNS: "tuple[re.Pattern[str], ...]" = (
    # A scheme, and the whole run of scheme characters before it: tried only
    # where such a run starts (the look-behind), so a long `a.a.a...` costs
    # one pass, not one per dot. The possessive `++` changes nothing
    # measurable on top of that (task 10c, C43); it stays as a second guard.
    _p(rf"(?<![a-z0-9+.\-])[a-z0-9+.\-]++:{_SL}{_SL}[^\s\"'`<>)\]]*"),
    # The same, with a bracketed IPv6 host (`http://[::1]/x`).
    _p(rf"(?<![a-z0-9+.\-])[a-z0-9+.\-]++:{_SL}{_SL}{_V6}[^\s\"'`<>)\]]*"),
    # `www.` and all that follows it.
    _p(r"\bwww\.[^\s\"'`<>)\]]+"),
    # A same-protocol link, its slashes plain or JSON escaped, with all that
    # follows the host (`\/\/cdn.shop.io;jsessionid=S` goes whole).
    _p(rf"(?<![:\w/]){_SL}{_SL}[a-z0-9\-]+(?:\.[a-z0-9\-]+)+{_TAIL}"),
    # A dotted host with a path or a port -- not the two code shapes.
    _p(rf"(?<![\w.@/])(?!{_CONSTANT_AT})(?!{_TERNARY_AT}){_HOST}"
       rf"(?:{_SL}[a-z_~%]{_TAIL}|:\d{{2,5}}\b{_TAIL})"),
    # A dotless host with a port and a path.
    _p(rf"(?<![^\s\"'`(=])[a-z][a-z0-9\-]*:\d{{2,5}}{_SL}{_TAIL}"),
    _p(r"\blocalhost:\d{2,5}\b"),
    _p(r"""(?<=["'`])[a-z][a-z0-9\-]*:\d{2,5}(?=["'`])"""),
    # IPv4 and bracketed IPv6, with a port or a path.
    _p(rf"(?<![\w.])(?:\d{{1,3}}\.){{3}}\d{{1,3}}(?::\d{{2,5}}\b|{_SL}){_TAIL}"),
    _p(rf"{_V6}(?::\d{{2,5}}\b|{_SL}){_TAIL}"),
    # A bare name under a generic top-level domain.
    _p(rf"(?<![\w.@/])(?:[a-z0-9\-]+\.)+{_TLDS}\b(?![.\w(])"),
    # A dotted host with any path where a string or an attribute value starts
    # (`"api.example.io/2.0/users"`, `src=cdn.example.io/3.6.0/lib.js`,
    # `url(cdn.example.io/3/x.png)`): code divides by a number
    # (`a.length/2`), but not at the start of a string. Tried only right
    # after a quote or one of those few openings, so each try runs to the
    # next stop character at most.
    _p(rf"{_VALUE_AT}{_HOST}{_SL}{_TAIL}"),
    # A host under a top-level domain in punycode (`xn--p1ai`), with all that
    # follows it: no code names a property `xn--`. Tried only where a run of
    # name characters starts, so a long run costs one pass.
    _p(rf"(?<![\w.@/\-])(?:[a-z0-9](?:[a-z0-9\-]*[a-z0-9])?\.)+xn--[a-z0-9\-]+{_TAIL}"),
)
_STOP = "\t\n\v\f\r \"'`<>)]"
#: The two with an IPv6 address in them, which takes a `]`.
_TAKES_STOP = frozenset({1, 9})

#: The scrub of e10bdb6, verbatim but for its first branch, the scheme
#: (`\b[a-z][a-z0-9+.\-]*://[^\s"'`<>)\]]+`). That branch alone costs one
#: pass per dot on a long `a.a.a...`. It is left out because the scheme
#: pattern above covers every match it made: that pattern starts at the start
#: of the same run of scheme characters, at or before where the branch would,
#: and its tail stops at the same characters. Leaving it out cannot uncover
#: anything else e10bdb6 matched either: each of its matches ends at one of
#: those stop characters or the end of the text, no other branch crosses one,
#: so the rest of the scan lines up again after it. The floor test compares
#: against the whole verbatim scrub (`test_everything_the_old_scrub_...`).
_E10BDB6 = _p(
    r"(?:\bwww\.[^\s\"'`<>)\]]+"
    r"|(?<![:\w/])//[a-z0-9\-]+(?:\.[a-z0-9\-]+)+(?:[/:][^\s\"'`<>)\]]*)?"
    rf"|(?<![\w.@/]){_HOST}(?:/[a-z_~%]{_TAIL}|:\d{{2,5}}\b{_TAIL})"
    r"|(?<![\w.@/])(?:[a-z0-9\-]+\.)+(?:com|net|org|edu|gov)\b(?![.\w(])"
    r")")
#: Its matches that start as one of the two code shapes are its own to drop.
_DELIBERATE = _p(rf"{_CONSTANT_AT}|{_TERNARY_AT}")

# A quoted path from the site's root, its slashes plain or JSON escaped. Its
# inside (group 2) is replaced; the quotes are only looked at, never taken, so
# one string's closing quote can open the next.
_ROOT_PATH = _p(
    r"""(?<=(["'`]))((?:/(?![/.])|\\/(?!\\?/|\.))(?=[^"'`\s]*[a-z0-9])[^"'`\s]*)(?=\1)""")

# What a file name may be, to be said and shown: short, no spaces, no address.
_NAME = re.compile(r"[\w.\-+@~/]{1,80}")


def _every_match(pattern: "re.Pattern[str]", text: str,
                 takes_stop: bool = False) -> "Iterator[re.Match[str]]":
    """Every match of the pattern that `finditer` would hide behind another.

    `finditer` resumes after each match, so a match can hide the pattern's
    own next one: when a match may take a stop character (an IPv6 address's
    `]`), the tail before it eats the start of the next match, and what
    followed is kept (`/[::1]/[fe80::2]/secret`). For such a pattern the next
    search resumes one place after each match's start, which finds a match at
    every place one starts (a match is decided by where it starts, not by
    where the search began). Any other resumes at the match's end, which
    keeps a long run of starts (`www.www.www...`) from being read once per
    start: a later match of the same pattern that began inside this one and
    ended beyond it would have to take the stop character this one ended at.
    (e10bdb6 is one alternation, so its `//www.x.io` hides its own `www.`
    branch; the `www.` pattern finds that on its own.) The gate tests hold
    the union to every pattern's match at every start, so a hidden match
    any pattern can still find is a failing test, not a leak."""
    at = 0
    while (m := pattern.search(text, at)) is not None:
        yield m
        at = m.start() + 1 if takes_stop else max(m.end(), m.start() + 1)


def pattern_spans(text: str) -> "list[tuple[str, list[tuple[int, int]]]]":
    """Each pattern's own spans in `text`, by name, before the union: what
    the tests hold the union to."""
    out = [(f"pattern {i}",
            [m.span() for m in _every_match(p, text, i in _TAKES_STOP)])
           for i, p in enumerate(_PATTERNS)]
    out.append(("e10bdb6", [m.span() for m in _every_match(_E10BDB6, text)
                            if not _DELIBERATE.match(text, m.start())]))
    out.append(("root path", [m.span(2) for m in _every_match(_ROOT_PATH, text)]))
    return out


def address_spans(text: str) -> "list[tuple[int, int]]":
    """Every span any pattern matches, overlapping ones merged, in order."""
    spans = sorted(s for _, found in pattern_spans(text) for s in found if s[1] > s[0])
    merged: "list[tuple[int, int]]" = []
    for a, b in spans:
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def without_addresses(text: str) -> str:
    """`text` with every address replaced by `ADDRESS`, once per merged span."""
    out, at = [], 0
    for a, b in address_spans(text):
        out.append(text[at:a])
        out.append(ADDRESS)
        at = b
    out.append(text[at:])
    return "".join(out)


def has_address(text: str) -> bool:
    return bool(address_spans(text))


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
    `public` is the add-on's own word that the file is public; anything else
    is not, and a name of a file that is not public is never said aloud.
    """

    name: "str | None"
    line: int
    column: int
    snippet: str
    reason: "str | None"
    public: bool = False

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
        public=result.get("public") is True,
    )


def for_model(p: Place) -> str:
    """What the model is given for one place: a file name (or nothing) and the
    piece, with every address replaced."""
    head = f"file: {p.name}" if p.name else "file: (name withheld)"
    return f"{head}, line {p.line}\n{without_addresses(p.snippet)}"
