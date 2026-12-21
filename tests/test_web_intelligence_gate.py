"""The gate: what of a watched page's files may reach a model without a yes.

`automation/web_intelligence/gate.py` decides, per place a search found,
whether it may go to a model as it is. Pinned here, one rule per test:

  - only `public: true` AND a window the strict secret check leaves unchanged
    passes without a yes;
  - a secret just outside the piece, inside the window, still asks;
  - a window that is missing, or does not contain its own piece, asks;
  - a file name the secret check would change, or that is an address, is
    withheld; addresses inside text are replaced before anything is sent.

No model, no network, no desktop.

Run with:  py -3.11 -m pytest tests/test_web_intelligence_gate.py -v
"""
from __future__ import annotations

import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from assistant.automation.web_intelligence import gate  # noqa: E402

# Inert, hand-written, secret-shaped: the strict redactor takes it out.
# An obviously fake key, assembled at run time so no key-shaped literal sits
# in a public repo. The redactor catches it by its `apiKey =` label.
FAKE_KEY = "NOT" + "REAL" + "-fake-" + "x9" * 6
SECRET = 'const apiKey = "' + FAKE_KEY + '";'
PIECE = "function upgradeCost(level) { return baseCost * level; }"


def addon_result(**over):
    """A result as the add-on sends it (`search.js`)."""
    r = {"fileId": 3, "fileName": "app.js", "type": "script", "line": 12,
         "column": 5, "snippet": PIECE,
         "scanWindow": "/* before */\n" + PIECE + "\n/* after */",
         "public": True, "reason": "public"}
    r.update(over)
    return r


# ─── needs_approval ──────────────────────────────────────────────────────────

def test_a_public_clean_piece_needs_no_yes():
    assert gate.needs_approval(addon_result()) is None


@pytest.mark.parametrize("public", [False, None, "true", 1])
def test_anything_but_public_true_needs_a_yes(public):
    reason = gate.needs_approval(addon_result(public=public))
    assert reason and gate.NOT_PUBLIC in reason


def test_a_secret_just_outside_the_piece_still_needs_a_yes():
    """The piece itself is clean; the key sits in the margin the add-on adds
    around it. Checking only the piece would pass it."""
    window = SECRET + "\n" + PIECE + "\n"
    result = addon_result(scanWindow=window)
    assert gate.needs_approval({**result, "scanWindow": result["snippet"]}) is None, \
        "the piece alone must be clean, or this test proves nothing"
    reason = gate.needs_approval(result)
    assert reason and gate.MAY_HOLD_SECRET in reason


def test_a_secret_in_the_piece_needs_a_yes():
    piece = SECRET + " " + PIECE
    reason = gate.needs_approval(addon_result(snippet=piece, scanWindow=piece))
    assert reason and gate.MAY_HOLD_SECRET in reason


@pytest.mark.parametrize("window", [None, 42, "something else entirely"])
def test_a_window_that_cannot_be_checked_needs_a_yes(window):
    """No window, or one that does not contain its own piece: the check never
    saw the text that would be sent, so it cannot pass it."""
    reason = gate.needs_approval(addon_result(scanWindow=window))
    assert reason and gate.NOT_CHECKABLE in reason


def test_the_checked_field_names_are_judged_the_same_way():
    """`session.search` renames the fields; the rule must not change with it."""
    checked = {"public": True, "raw_snippet": PIECE,
               "scan_window": SECRET + PIECE, "snippet": PIECE}
    assert gate.MAY_HOLD_SECRET in gate.needs_approval(checked)
    checked["scan_window"] = PIECE
    assert gate.needs_approval(checked) is None


def test_a_piece_that_looks_secret_alone_asks_though_its_window_does_not():
    """The other direction: cut out of a longer word, the piece starts at a
    label (`password=`) that its window does not have at a word start. Only
    the check of the piece itself holds it."""
    value = "Zk9fQ2xVrT8mNp1Lw0"
    window = "xmypassword=" + value
    piece = "password=" + value
    assert piece in window
    assert gate.needs_approval(addon_result(snippet=window, scanWindow=window)) is None, \
        "the window alone must be clean, or this test proves nothing"
    reason = gate.needs_approval(addon_result(snippet=piece, scanWindow=window))
    assert reason == gate.MAY_HOLD_SECRET


def test_both_reasons_are_given_when_both_hold():
    reason = gate.needs_approval(addon_result(public=False,
                                              scanWindow=SECRET + PIECE))
    assert gate.NOT_PUBLIC in reason and gate.MAY_HOLD_SECRET in reason


# ─── names and addresses ─────────────────────────────────────────────────────

def test_a_plain_name_is_kept():
    assert gate.shown_name("app.js") == "app.js"
    assert gate.shown_name("chunks/") == "chunks/"


@pytest.mark.parametrize("name", [
    "k9F3kq7WbQ2eZvKYlo2C8a9F3kq7WbQ2eZvK.js",   # the secret check changes it
    "https://cdn.example/app.js",                  # an address
    "//cdn.example/app.js",
    "my file.js",                                  # not plain
    "x" * 81 + ".js",                              # too long
    "",
    None,
    42,
])
def test_a_name_that_is_not_plain_or_could_carry_a_secret_is_withheld(name):
    assert gate.shown_name(name) is None


@pytest.mark.parametrize("name", ["evil.com", "www.evil.org", "cdn.shop.io/app.js",
                                  "10.0.0.1/app.js"])
def test_a_name_that_is_an_address_is_withheld(name):
    """Plain enough for the name rule and clean for the secret check: only
    the address check withholds it."""
    from assistant.core.redact import redact_secrets_strict
    assert gate._NAME.fullmatch(name), "the name rule would hold it"
    assert redact_secrets_strict(name) == name, "the secret check would hold it"
    assert gate.shown_name(name) is None


@pytest.mark.parametrize("name", ["app.min.js", "main.chunk.css", "vendor-1a2b.js"])
def test_an_ordinary_file_name_with_dots_is_kept(name):
    assert gate.shown_name(name) == name


@pytest.mark.parametrize("text", [
    "fetch('https://api.example/v1/cost?key=1')",
    'src="//cdn.example/lib.js"',
    "see www.example.org/help",
    "ws://localhost:9000/socket",
])
def test_addresses_are_replaced_before_anything_is_sent(text):
    out = gate.without_addresses(text)
    assert gate.ADDRESS in out
    assert "://" not in out and "www." not in out and "//cdn" not in out


def test_ordinary_code_is_not_mistaken_for_an_address():
    code = "a = b // 2; // comment\nx.y.z = 3;"
    assert gate.without_addresses(code) == code


@pytest.mark.parametrize("text", [
    'fetch("api.example.com/v1/orders")',       # host and path, no scheme
    "see api.example.com/v1 please",            # the same, in a question
    "cdn.example.net:8443",                     # host and port
    "load api.example.io/v1/items now",         # host and path, any TLD
    'const host = "api.example.com";',          # bare host, generic TLD
    "shop.example.org is down",
    'fetch("/api/v2/users")',                   # path from the site's root
    "go('/login?next=1')",
    "fetch(`/checkout?step=2`)",
])
def test_scheme_less_hosts_and_root_paths_are_replaced(text):
    out = gate.without_addresses(text)
    assert gate.ADDRESS in out, out
    for piece in ("example.com", "example.net", "example.org", "example.io/",
                  "/api/", "/login",
                  "/checkout"):
        assert piece not in out, out
    assert gate.has_address(text)


@pytest.mark.parametrize("text, gone", [
    # JSON-escaped slashes: a scheme, a same-protocol link, a root path.
    ('x = "https:\\/\\/api.example.io\\/v1"', "example.io"),
    ('"\\/\\/cdn.example.io\\/lib.js"', "cdn.example"),
    ('"\\/api\\/v2\\/orders"', "orders"),
    # A host with no dot, with a port.
    ("localhost:8080/api", "8080"),
    ('fetch("localhost:3000")', "3000"),
    ("go to localhost:3000 now", "3000"),
    ("intranet:8080/status", "intranet"),
    ('"devbox:9000"', "devbox"),
    # An IP address with a port or a path.
    ("10.0.0.7:8080", "10.0.0.7"),
    ("192.168.1.20/admin", "192.168"),
    ("fetch('10.1.2.3:3000/x')", "10.1"),
    ("[::1]:8080", "::1"),
    ("[fe80::1]:443", "fe80"),
    # A dotted host with a port and no path, any last label.
    ("api.example.io:8443", "example"),
    ("svc.internal.example:8443", "internal"),
    ("printer.local:631", "printer"),
    ("svc.internal:8080", "internal"),
    ("nas.lan:5000", "nas"),
    ("staging.app:3000", "staging"),
    ("example.dev:8443", "example"),
    # A host after `?` or `:`, with a path or a deeper name.
    ("x?api.example.io/v1", "example"),
    ("url:api.example.io/v1", "example"),
    ("a?api.example.io:8443/x", "example"),
    ("a:b.example.io:8443", "example"),
    # Mixed case.
    ("api.Example.IO/v1", "Example"),
    ("API.EXAMPLE.IO/v1", "EXAMPLE"),
    # Bracketed IPv6 with a path, and inside a scheme.
    ("[2001:db8::1]/x", "2001"),
    ("http://[::1]/x", "::1"),
    ("fetch('https://[2001:db8::1]:8443/v1')", "2001"),
    # A zone id, as a URL writes it.
    ("[fe80::1%25eth0]:80/x", "eth0"),
])
def test_escaped_dotless_and_numeric_addresses_are_replaced(text, gone):
    out = gate.without_addresses(text)
    assert gate.ADDRESS in out and gone not in out, out
    assert "]" not in out.replace(gate.ADDRESS, ""), f"a piece is left over: {out}"
    assert gate.has_address(text)


@pytest.mark.parametrize("code", [
    "Math.PI/scale",                 # deliberate: one dot, capitals, a slash
    "x=Math.PI/scale",
    "a?cfg.timeout:30",              # deliberate: a ternary's value
    "c?x.y:80",
    "c?a.b.c:80",                    # a ternary whose value is a deeper chain
    "ok?cfg.id:30",
    "{w:100/e}",                     # minified: a key, a number, a division
    "{ width:100 }",
    "{a:1,b:30}",
    "{[a]:30}",
    '"1.2.3"',                       # a version, not an address
    '"12:30"',
    "time 12:30/day",
])
def test_code_that_only_looks_like_a_host_and_port_is_left_alone(code):
    assert gate.without_addresses(code) == code
    assert not gate.has_address(code)


@pytest.mark.parametrize("code", [
    "this.state.items.map(x => x.id)",
    "window.location.href",
    "Math.max(a.b, c.d)",
    'import x from "./app.js"',
    'import y from "../lib/util.js"',
    "a.length / 2",
    "x.length/2",
    "config.api.baseUrl",
    't("cart.items.title")',
    '"jquery.min.js"',
    'path.join(dir, "/")',
    "r = /ab+c/i",
    "x = cond ? a.b : 80",
])
def test_ordinary_code_chains_and_module_paths_are_left_alone(code):
    assert gate.without_addresses(code) == code
    assert not gate.has_address(code)


@pytest.mark.parametrize("text, why", [
    ("obj.count/total", "a property divided by a name with no space: scrubbed"),
    ("this.width/scale", "the same, with a lower-case last label"),
    (" b:100/e", "a name after a space, a number, a slash: read as host:port/path"),
    ('"key:30"', "a whole quoted name:number string: read as host:port"),
    ("x ? cfg.id:30", "a two-letter last label after a space: read as host:port"),
    ("cfg.timeout:30", "a one-dot name and a number, not after `?`: read as host:port"),
    ("this.ratio:30", "the same"),
])
def test_the_scrub_errs_toward_scrubbing(text, why):
    assert gate.ADDRESS in gate.without_addresses(text), why


@pytest.mark.parametrize("text", ["see www.intranet now", "www.intranet",
                                  'go("www.devbox")'])
def test_a_www_name_with_no_known_top_level_domain_is_still_an_address(text):
    """Only the `www.` rules find these: no listed TLD, no path, no port."""
    assert gate.has_address(text)
    out = gate.without_addresses(text)
    assert gate.ADDRESS in out and "www." not in out, out


@pytest.mark.parametrize("text", ["client.net(url)", "app.org.internal", "x.com.y",
                                  "pkg.edu_tools"])
def test_a_call_or_a_longer_dotted_name_is_not_a_bare_address(text):
    """The bare-TLD rule stops where code goes on: a call after the name, or
    a longer dotted name. Over-scrubbing these would cost the model the code."""
    assert not gate.has_address(text)
    assert gate.without_addresses(text) == text


@pytest.mark.parametrize("text, gone", [
    # A dotted host whose path starts with a digit, where a string or an
    # attribute value starts: code divides by a number (`a.length/2`), but
    # not at the start of a string.
    ('"api.example.io/2.0/users"', "example"),
    ("'api.example.io/2.0/users'", "users"),
    ("`api.example.io/2.0/users`", "users"),
    ('src="cdn.example.io/3.6.0/lib.js"', "cdn"),
    ('"git.corp.internal/1234"', "corp"),
    ('x = {"url":"api.example.io/2/items?key=S"}', "key"),
    ('\\"api.example.io/2.0/users\\"', "users"),
    ("src=cdn.example.io/3.6.0/lib.js", "cdn"),
    ("href=git.corp.internal/1234", "corp"),
    ("url(cdn.example.io/3/img.png)", "cdn"),
    ('"api.example.io\\/2\\/users"', "users"),
    ('"api.example.io/-/x"', "example"),
    # A top-level domain in punycode, with or without a path.
    ('"xn--80ak6aa92e.xn--p1ai/path"', "xn--"),
    ("xn--80ak6aa92e.xn--p1ai/path", "xn--"),
    ("see xn--80ak6aa92e.xn--p1ai now", "xn--"),
    ("shop.xn--p1ai:8443/x", "shop"),
    ("api.xn--80ak6aa92e.xn--p1ai", "api"),
])
def test_digit_first_paths_in_strings_and_punycode_hosts_are_replaced(text, gone):
    out = gate.without_addresses(text)
    assert gate.ADDRESS in out and gone not in out, out
    assert gate.has_address(text)


@pytest.mark.parametrize("code", [
    "a.length/2", "x = a.length/2", "w=e.width/2", "(n.size/1024).toFixed(1)",
    '"a.b"', '"jquery.min.js"', '"./app.js/2"', '"1.2.3/4"', "x.y/2.5",
    "s.xn", "xn--abc", "a.xn", '"x.y"',
])
def test_division_and_plain_strings_are_not_read_as_digit_first_paths(code):
    assert gate.without_addresses(code) == code
    assert not gate.has_address(code)


@pytest.mark.parametrize("text", [
    'const host = "api.example.io";',     # a bare host whose TLD is not generic
    "api.example.io",
    "user@example.com",                   # a mail address
    "fetch(base + '2024/report')",        # a path not from the root
    "fetch(`${base}/orders`)",            # a path after a template expression
    "10.0.0.7",                           # a bare IP address
    "intranet:8080",                      # a dotless host and port, unquoted, no path
    "Example.IO/v1",                      # one dot, capitals, a path: the Math.PI shape
    "a?printer.local:631",                # after `?`, one dot, a port: the ternary shape
    "https:\\u002F\\u002Fx.io",           # slashes escaped as \u002F
    "{host:'api',port:8080}",             # an address built from parts
    # A digit-first path is caught only where a string or a value starts; in
    # prose or mid-string it reads as a division (`a.length/2`).
    "see api.example.io/2.0/users",
    '"GET api.example.io/2.0/users"',
    "data=cdn.example.io/3.6.0/lib.js",   # an attribute not known to hold one
])
def test_what_the_address_scrub_still_lets_through(text):
    """Pinned so the gap is a decision, not a surprise. None of these is sent
    without the add-on finding the file public and the secret check passing;
    the person's yes is the control for everything else (design 6.1)."""
    assert gate.without_addresses(text) == text


@pytest.mark.parametrize("text, gone", [
    # a ternary's value, with something address-like after the number
    ("?evil.example:8080?key=S", "key"),
    ("?db.internal:5432#pw=S", "pw"),
    ("a?shop.io:80%2Fadmin%3Ftoken%3DS", "token"),
    ("a?shop.io:80/admin", "admin"),
    ("a?shop.io:80@x", "shop"),
    ("a?shop.io:80,token=S", "token"),
    # the constant shape, with more than one plain name after the slash
    ("EVIL.IO/users/S", "users"),
    ("A.IO/x,token=S", "token"),
    ("Shop.COM/reset?t=S", "reset"),
    ("Shop.COM/x#t=S", "t=S"),
    ("Shop.COM/x.y", "Shop"),
    ("Shop.COM\\/x\\/y", "Shop"),
    ("x=EVIL.IO/users/S;", "users"),
])
def test_the_code_shapes_are_exempt_only_with_nothing_address_like_after(text, gone):
    out = gate.without_addresses(text)
    assert gone not in out, out


@pytest.mark.parametrize("code", ["Math.PI/scale;", "(Math.PI/scale)", "Math.PI/scale ",
                                  "a?cfg.timeout:30}", "[a?cfg.timeout:30]",
                                  "a?cfg.timeout:30)"])
def test_the_code_shapes_still_pass_where_code_ends_them(code):
    assert gate.without_addresses(code) == code


# ─── the scrub of e10bdb6 is a floor ─────────────────────────────────────────
#
# Public pieces reach a model with no yes, so the scrub is their only control:
# a change to it may add, never lose. This is the e10bdb6 scrub, copied as it
# was, and everything it replaced must still be replaced -- except the two code
# shapes left alone on purpose, each pinned below as a real difference.
import re  # noqa: E402

_OLD_HOST = r"(?:[a-z0-9](?:[a-z0-9\-]*[a-z0-9])?\.)+[a-z]{2,24}"
_OLD_TAIL = r"[^\s\"'`<>)\]]*"
_OLD_URL = re.compile(
    r"(?:\b[a-z][a-z0-9+.\-]*://[^\s\"'`<>)\]]+"
    r"|\bwww\.[^\s\"'`<>)\]]+"
    r"|(?<![:\w/])//[a-z0-9\-]+(?:\.[a-z0-9\-]+)+(?:[/:][^\s\"'`<>)\]]*)?"
    rf"|(?<![\w.@/]){_OLD_HOST}(?:/[a-z_~%]{_OLD_TAIL}|:\d{{2,5}}\b{_OLD_TAIL})"
    r"|(?<![\w.@/])(?:[a-z0-9\-]+\.)+(?:com|net|org|edu|gov)\b(?![.\w(])"
    r")",
    re.IGNORECASE)
_OLD_ROOT = re.compile(r"""(["'`])/(?![/.])(?=[^"'`\s]*[a-z0-9])[^"'`\s]*\1""",
                       re.IGNORECASE)


def _old_spans(text: str) -> list[str]:
    return ([m.group(0) for m in _OLD_URL.finditer(text)]
            + [m.group(0)[1:-1] for m in _OLD_ROOT.finditer(text)])


# The 7b63075 scrub, copied as it was: a later round may not lose what any
# earlier one removed, so the floor is every earlier round, not only the first.
_R1_SL = r"\\?/"
_R1_V6 = r"\[[0-9a-f]*:[0-9a-f:.]*\]"
_R1_CONSTANT = rf"(?!(?-i:[A-Za-z][A-Za-z0-9]*\.[A-Z]{{2,24}}){_R1_SL})"
_R1_TERNARY = r"(?!(?<=\?)[a-z0-9\-]+\.[a-z]{2,24}:\d{2,5}(?![\w.:/\\]))"
_R1_URL = re.compile(
    rf"(?:\b[a-z][a-z0-9+.\-]*:{_R1_SL}{_R1_SL}(?:{_R1_V6})?[^\s\"'`<>)\]]*"
    r"|\bwww\.[^\s\"'`<>)\]]+"
    rf"|(?<![:\w/\\]){_R1_SL}{_R1_SL}[a-z0-9\-]+(?:\.[a-z0-9\-]+)+(?:(?:{_R1_SL}|:){_OLD_TAIL})?"
    rf"|(?<![\w.@/]){_R1_CONSTANT}{_R1_TERNARY}{_OLD_HOST}"
    rf"(?:{_R1_SL}[a-z_~%]{_OLD_TAIL}|:\d{{2,5}}\b{_OLD_TAIL})"
    rf"|(?<![^\s\"'`(=])[a-z][a-z0-9\-]*:\d{{2,5}}{_R1_SL}{_OLD_TAIL}"
    r"|\blocalhost:\d{2,5}\b"
    r"""|(?<=["'`])[a-z][a-z0-9\-]*:\d{2,5}(?=["'`])"""
    rf"|(?<![\w.])(?:\d{{1,3}}\.){{3}}\d{{1,3}}(?::\d{{2,5}}\b|{_R1_SL}){_OLD_TAIL}"
    rf"|{_R1_V6}(?::\d{{2,5}}\b|{_R1_SL}){_OLD_TAIL}"
    rf"|(?<![\w.@/])(?:[a-z0-9\-]+\.)+(?:com|net|org|edu|gov)\b(?![.\w(])"
    r")",
    re.IGNORECASE)
_R1_ROOT = re.compile(
    r"""(["'`])(?:/(?![/.])|\\/(?!\\?/|\.))(?=[^"'`\s]*[a-z0-9])[^"'`\s]*\1""",
    re.IGNORECASE)


def _covered(text: str, url: "re.Pattern", root: "re.Pattern") -> None:
    """Every character an earlier scrub replaced is replaced now.

    Compared by position, not by "the old span no longer appears": a match
    that stops early (`[address]\\/users/secret-id`) also removes the old
    span as a string, and keeps the part that mattered."""
    new = gate.address_spans(text)
    for m in url.finditer(text):
        for i in range(m.start(), m.end()):
            assert any(a <= i < b for a, b in new), (
                f"{text!r}: an earlier scrub replaced {m.group(0)!r}, now "
                f"{gate.without_addresses(text)!r}")
    out = gate.without_addresses(text)
    for m in root.finditer(text):
        assert m.group(0)[1:-1] not in out, (
            f"{text!r}: an earlier scrub replaced {m.group(0)!r}, now {out!r}")


_PREFIXES = ["", " ", "x?", "url:", "a:", "(", "=", "'", '"', "`", "{", ",", "\n",
             "fetch(", "src=", "@"]
_HOSTS = ["api.example.io", "printer.local", "svc.internal", "nas.lan",
          "staging.app", "example.dev", "api.Example.IO", "API.EXAMPLE.IO",
          "cdn.example.net", "a.b.c", "shop.example.org", "x-1.example.co",
          "obj.count", "Math.PI", "cfg.timeout"]
_SUFFIXES = ["", "/v1", ":8443", ":8443/x", "/", "/v1?x=1", ":80", "/_next",
             "/%20", "/~u", ":8443'", "/v1)"]
_PATHS = ['"/api/v2/orders"', "'/login?next=1'", "`/checkout?step=2`", '"/a"',
          "fetch('/x/y')", "https://shop.example/cart?id=1", "wss://a.example:9/x",
          "//cdn.example/lib.js", "www.example.org/help", "git+ssh://h.example/r",
          "see https://a.example.", "ws://localhost:9000/socket",
          'x="a\\//cdn.example.com/lib.js"', "?:\\//api.example.io/v1",
          "\\\\//cdn.example.io/lib.js",
          "//cdn.example.com\\/users\\/secret-id",
          '"//cdn.example.com\\/users\\/secret-id"',
          "x=//api.example.io\\/v1\\/key"]
#: Every prefix, and a backslash or two, before a same-protocol link.
_LINKS = ["//cdn.example.com/lib.js", "//api.example.io/v1", "//a.example:8443/x",
          "//cdn.example.com\\/users\\/secret-id", "//a.example:8443\\/x",
          "\\/\\/cdn.example.com\\/lib.js",
          # A query, a fragment or a user part straight after the host: e10bdb6
          # took all of each through its `www.` branch.
          "\\/\\/www.shop.io?token=S", "\\/\\/www.shop.io#S", "\\/\\/www.shop.io@x/S",
          "//www.shop.io?token=S", "//www.shop.io#S", "//www.shop.io@x/S",
          # Any other character straight after the host (a1c15d9 lost these).
          "\\/\\/www.shop.io;jsessionid=S", "\\/\\/www.shop.io&token=S",
          "\\/\\/www.shop.io%3Ftoken%3DS", "\\/\\/www.shop.io\\/users/S",
          "\\/\\/cdn.shop.io;jsessionid=S", "//cdn.shop.io&token=S",
          "//www.shop.io;jsessionid=S"]
_LINK_PREFIXES = ["\\", "a\\", "\\\\", "?:\\", "=\\"]


def _deliberately_left(text: str) -> bool:
    """The two shapes the new scrub leaves alone on purpose."""
    return bool(re.search(r"(?<![\w.@/])[A-Za-z][A-Za-z0-9]*\.[A-Z]{2,24}/", text)
                or re.search(r"\?[a-z0-9\-]+\.[a-z]{2,24}:\d{2,5}(?![\w.:/\\])",
                             text, re.IGNORECASE))


def _corpus():
    for pre in _PREFIXES:
        for host in _HOSTS:
            for suf in _SUFFIXES:
                yield pre + host + suf
    yield from _PATHS
    for pre in _PREFIXES + _LINK_PREFIXES:
        for link in _LINKS:
            yield pre + link


def test_everything_the_old_scrub_replaced_is_still_replaced():
    checked = 0
    for text in _corpus():
        spans = _old_spans(text)
        if not spans or _deliberately_left(text):
            continue
        checked += 1
        _covered(text, _OLD_URL, _OLD_ROOT)
    assert checked > 500, f"compared only {checked} cases"


def test_everything_the_7b63075_scrub_replaced_is_still_replaced():
    """The second round's floor: nothing it removed comes back."""
    checked = 0
    for text in _corpus():
        if not (_R1_URL.search(text) or _R1_ROOT.search(text)):
            continue
        checked += 1
        _covered(text, _R1_URL, _R1_ROOT)
    assert checked > 500, f"compared only {checked} cases"


def _alternation_of(*, tail_start: str, escaped_lookbehind: str) -> "re.Pattern":
    """The bf18b0d and a1c15d9 scrubs, copied as they were: they differed from
    each other only in the two same-protocol branches."""
    sl, host, tail = r"\\?/", _OLD_HOST, _OLD_TAIL
    v6 = r"\[[0-9a-f]*:[0-9a-f:.]*(?:%(?:25)?[\w.\-]+)?\]"
    constant = rf"(?!(?-i:[A-Za-z][A-Za-z0-9]*\.[A-Z]{{2,24}}){sl})"
    ternary = r"(?!(?<=\?)[a-z0-9\-]+\.[a-z]{2,24}:\d{2,5}(?![\w.:/\\]))"
    return re.compile(
        rf"(?:\b[a-z][a-z0-9+.\-]*:{sl}{sl}(?:{v6})?[^\s\"'`<>)\]]*"
        r"|\bwww\.[^\s\"'`<>)\]]+"
        rf"|(?<![:\w/])//[a-z0-9\-]+(?:\.[a-z0-9\-]+)+(?:(?:{sl}|{tail_start}){tail})?"
        rf"|(?<!{escaped_lookbehind}){sl}{sl}[a-z0-9\-]+(?:\.[a-z0-9\-]+)+"
        rf"(?:(?:{sl}|{tail_start}){tail})?"
        rf"|(?<![\w.@/]){constant}{ternary}{host}"
        rf"(?:{sl}[a-z_~%]{tail}|:\d{{2,5}}\b{tail})"
        rf"|(?<![^\s\"'`(=])[a-z][a-z0-9\-]*:\d{{2,5}}{sl}{tail}"
        r"|\blocalhost:\d{2,5}\b"
        r"""|(?<=["'`])[a-z][a-z0-9\-]*:\d{2,5}(?=["'`])"""
        rf"|(?<![\w.])(?:\d{{1,3}}\.){{3}}\d{{1,3}}(?::\d{{2,5}}\b|{sl}){tail}"
        rf"|{v6}(?::\d{{2,5}}\b|{sl}){tail}"
        rf"|(?<![\w.@/])(?:[a-z0-9\-]+\.)+(?:com|net|org|edu|gov)\b(?![.\w(])"
        r")",
        re.IGNORECASE)


_BF18B0D_URL = _alternation_of(tail_start=":", escaped_lookbehind=r"[:\w/\\]")
_A1C15D9_URL = _alternation_of(tail_start="[:?#@]", escaped_lookbehind=r"[:\w/]")


@pytest.mark.parametrize("url", [_BF18B0D_URL, _A1C15D9_URL],
                         ids=["bf18b0d", "a1c15d9"])
def test_everything_the_later_rounds_replaced_is_still_replaced(url):
    checked = 0
    for text in _corpus():
        if not (url.search(text) or _R1_ROOT.search(text)):
            continue
        checked += 1
        _covered(text, url, _R1_ROOT)
    assert checked > 500, f"compared only {checked} cases"


# ─── the scrub is a union ────────────────────────────────────────────────────

# A pattern's match that takes the start of its own next one (`[fe80::2]`
# begins inside the first address's tail, and `]` stops it).
_SELF_OVERLAP = [
    "http://x.example/[::1]/[fe80::2]/secret-id",
    "[::1]/[fe80::2]/secret-id",
    "[::1]/a[fe80::2]:8443/secret-id",
    "x://a/b://[::1]/secret-id",
    "http://[::1]/x[::2]/secret-id",
    '"/a"/secret-id"',
    "//www.shop.io?token=S",
    "//cdn.www.shop.io?token=S",
]


@pytest.mark.parametrize("text", _SELF_OVERLAP)
def test_a_pattern_cannot_hide_its_own_next_match(text):
    out = gate.without_addresses(text)
    assert "secret" not in out and "token" not in out, out


def test_only_the_patterns_named_as_taking_a_stop_character_take_one():
    """`_every_match` resumes at a match's end for every other pattern; that
    is safe only while their matches never take one."""
    taken = set()
    for text in list(_corpus()) + _ADVERSE_SMALL + _SELF_OVERLAP:
        for i, p in enumerate(gate._PATTERNS):
            for m in p.finditer(text):
                if any(c in gate._STOP for c in m.group()):
                    taken.add(i)
                    assert i in gate._TAKES_STOP, (i, text, m.group())
    assert taken == set(gate._TAKES_STOP), "walked nothing"

def test_every_pattern_s_own_matches_are_replaced_whatever_the_others_match():
    """The property, generically: for every pattern and every corpus string,
    the result covers that pattern's own matches -- so no pattern can hide
    another's, and adding one can only remove more."""
    def every_start(p, text):
        """The pattern's match at every place one starts -- so a pattern
        whose match hides its own next one is held to that one too."""
        at = 0
        while (m := p.search(text, at)) is not None:
            yield m
            at = m.start() + 1

    def own_spans(text):
        """Each pattern alone, computed here -- not by the code under test."""
        for i, p in enumerate(gate._PATTERNS):
            yield f"pattern {i}", [m.span() for m in every_start(p, text)]
        yield "e10bdb6", [m.span() for m in every_start(gate._E10BDB6, text)
                          if not gate._DELIBERATE.match(text, m.start())]
        yield "root path", [m.span(2) for m in every_start(gate._ROOT_PATH, text)]

    walked = 0
    for text in list(_corpus()) + _ADVERSE_SMALL + _SELF_OVERLAP:
        merged = gate.address_spans(text)
        for name, spans in own_spans(text):
            for a, b in spans:
                walked += 1
                assert any(x <= a and b <= y for x, y in merged), (
                    f"{text!r}: {name} matched {text[a:b]!r}, now "
                    f"{gate.without_addresses(text)!r}")
    assert walked > 1000, "walked nothing"
    names = [n for n, _ in gate.pattern_spans("x")]
    assert "e10bdb6" in names and "root path" in names


_E10BDB6_SCHEME = re.compile(r"\b[a-z][a-z0-9+.\-]*://[^\s\"'`<>)\]]+", re.IGNORECASE)


def test_the_scheme_pattern_covers_the_e10bdb6_branch_it_stands_in_for():
    """`gate._E10BDB6` runs without its scheme branch (that branch is one pass
    per dot on long input); the scheme pattern must cover every match it
    made, alone, on every corpus string."""
    walked = 0
    for text in list(_corpus()) + _ADVERSE_SMALL + ["1.https://a.example/x",
                                                    "x-y.z+git://h.example/r?k=S"]:
        own = [m.span() for m in gate._PATTERNS[0].finditer(text)]
        for m in _E10BDB6_SCHEME.finditer(text):
            walked += 1
            assert any(a <= m.start() and m.end() <= b for a, b in own), text
    assert walked > 20, "walked nothing"


def test_a_merged_span_is_replaced_once_and_nothing_outside_is_touched():
    text = "a https://x.example/p?q=1 b www.y.example/q c"
    out = gate.without_addresses(text)
    assert out == "a [address] b [address] c"


def test_adding_a_pattern_only_removes_more(monkeypatch):
    texts = list(_corpus())
    before = {t: gate.address_spans(t) for t in texts}
    monkeypatch.setattr(gate, "_PATTERNS",
                        gate._PATTERNS + (re.compile(r"[a-z]+\.[a-z]+"),))
    for t in texts:
        after = gate.address_spans(t)
        for a, b in before[t]:
            assert any(x <= a and b <= y for x, y in after), t


@pytest.mark.parametrize("text", [
    "\\/\\/www.shop.io;jsessionid=S", "\\/\\/www.shop.io&token=S",
    "\\/\\/www.shop.io%3Ftoken%3DS", "\\/\\/www.shop.io\\/users/S",
    "u=\"\\\\/\\/www.shop.io;jsessionid=S\"", "\\\\/\\/www.shop.io&token=S",
    "//www.shop.io;jsessionid=S", "\\/\\/cdn.shop.io;jsessionid=S",
    "//cdn.shop.io&token=S", "//cdn.shop.io%3Ftoken%3DS",
])
def test_nothing_after_a_same_protocol_host_is_left(text):
    out = gate.without_addresses(text)
    assert "S" not in out.replace(gate.ADDRESS, ""), out
    assert "shop" not in out, out


@pytest.mark.parametrize("text, gone", [
    ("Math.PI/x https://evil.example/k", "evil"),
    ("Math.PI/a-b.example.com/x", "example.com"),
    ("Example.IO/v1 //cdn.example.io/k", "cdn"),
    ("a?cfg.timeout:30;\\/\\/cdn.example.io;k=S", "cdn"),
])
def test_the_code_shapes_cannot_keep_an_address_another_pattern_finds(text, gone):
    out = gate.without_addresses(text)
    assert gone not in out, out


# ─── time ────────────────────────────────────────────────────────────────────

_N = 60_000
_ADVERSE_SMALL = ["a." * 200 + "/", "//a" * 200, "\\/" * 300 + "a.b", "1." * 300,
                  "[" + ":" * 300, "www." * 200, "a-" * 300 + ".com",
                  "x?" + "a.b" * 200 + ":80", '"' + "/a" * 300 + '"']


@pytest.mark.parametrize("make", [
    lambda n: "a." * n + "/x",
    lambda n: "a" * (2 * n) + ".io/",
    lambda n: "//a" * n,
    lambda n: "\\/" * n,
    lambda n: "//" + "a." * n,
    lambda n: "1." * n + ":80",
    lambda n: "[" + "0:" * n,
    lambda n: "www." * n,
    lambda n: "x?" + "a.b:80" * (n // 3),
    lambda n: '"' + "/a" * n,
    lambda n: "Math.PI/" * (n // 4),
    lambda n: "a:1/" * (n // 2),
    lambda n: " a:12" * (n // 3),
    lambda n: "a.b/" * (n // 2),
    lambda n: "[0:" * (n // 2),
    lambda n: "\\/\\/a." * (n // 3),
    lambda n: "a" * n + "://" + "b" * n,
    lambda n: "(a:12/" * (n // 3),
    # where a pattern resumes inside its own match
    lambda n: "[::1]/" * (n // 6),
    lambda n: "http://a/" + "[::1]/" * (n // 6),
    lambda n: "a://" * (n // 4) + "]",
    lambda n: "a://[::1]/" * (n // 10),
    lambda n: '"/a"' * (n // 4),
    lambda n: "www." * (n // 4) + "]",
    lambda n: "[" + "0:" * (n // 2) + "]/",
    # the digit-first path and punycode patterns
    lambda n: '"' + "a." * n,
    lambda n: '"a.b' * (n // 2),
    lambda n: "src=a." * (n // 3),
    lambda n: "a." * n + "xn",
    lambda n: '"' + "a.b/" * (n // 2),
    lambda n: "a.xn" * (n // 2),
], ids=lambda f: "adverse")
def test_large_adversarial_input_is_scrubbed_in_bounded_time(make):
    """Grown in steps, so a quadratic pattern goes red at a small size
    instead of hanging the run at the large one."""
    import time as _time
    for n, limit in ((_N // 30, 0.15), (_N // 8, 0.3), (_N, 2.0)):
        text = make(n)
        start = _time.perf_counter()
        gate.without_addresses(text)
        gate.has_address(text)
        took = _time.perf_counter() - start
        assert took < limit, f"{len(text)} chars took {took:.2f}s"


_NEW_PATTERNS = (-2, -1)   # the digit-first path and punycode patterns (task 11)


@pytest.mark.parametrize("make", [
    lambda n: "a." * n + "/x", lambda n: "-a." * n, lambda n: "xn--" * n,
    lambda n: "a.xn--" * (n // 3), lambda n: "-a.xn--" * (n // 3),
    lambda n: '"' + "a." * n, lambda n: '"' + "-a." * n, lambda n: '"a.b' * (n // 2),
    lambda n: "src=" + "a-" * n, lambda n: '"' + "a-" * n + ".io",
    lambda n: "url(" * (n // 2), lambda n: '"' * n, lambda n: '"a.b/' * (n // 3),
], ids=lambda f: "adverse")
def test_the_patterns_added_in_task_11_are_linear_on_their_own(make):
    """Each new pattern alone, on every shape that makes the older ones slow:
    they add no backtracking of their own. Timed at the large size."""
    import time as _time
    for i in _NEW_PATTERNS:
        pattern = gate._PATTERNS[i]
        for n, limit in ((_N // 8, 0.3), (_N, 1.0)):
            text = make(n)
            start = _time.perf_counter()
            list(gate._every_match(pattern, text, False))
            took = _time.perf_counter() - start
            assert took < limit, f"pattern {i}: {len(text)} chars took {took:.2f}s"


@pytest.mark.parametrize("unit, end", [("-a.", ""), ("-a.b", "/"), (".-a", ""),
                                       ("-1.", ""), ("-a.", ".com"), ("x-a.", ":80"),
                                       ("a-", ".com"), ("a-", ".io/x"),
                                       # the same `-` shape, as punycode writes it
                                       ("a.xn--", ""), ("-a.xn--", ""), ("xn--", ""),
                                       ('"a-', ".io/2")])
def test_the_one_quadratic_shape_is_quick_at_the_largest_piece_scrubbed(unit, end):
    """A dotted host may start right after `-` (as in e10bdb6), so a long
    `-a.-a.` run is read again from every `-`. The scrub's inputs are bounded
    -- a piece at most `session.MAX_SNIPPET` -- and at twice that it must
    still be quick."""
    import time as _time
    from assistant.automation.web_intelligence import session
    length = 2 * session.MAX_SNIPPET
    text = (unit * (length // len(unit) + 1))[:length - len(end)] + end
    start = _time.perf_counter()
    gate.without_addresses(text)
    took = _time.perf_counter() - start
    assert took < 0.25, f"{len(text)} chars took {took:.3f}s"


@pytest.mark.parametrize("text", ["//cdn.example.com\\/users\\/secret-id",
                                  'x="//cdn.example.com\\/users\\/secret-id"',
                                  "//a.example:8443\\/x"])
def test_a_same_protocol_link_with_escaped_slashes_goes_whole(text):
    out = gate.without_addresses(text)
    assert "secret-id" not in out and "users" not in out and "8443" not in out, out
    assert gate.ADDRESS in out


@pytest.mark.parametrize("link", ["//", "\\/\\/"])
@pytest.mark.parametrize("host", ["www.shop.io", "cdn.shop.io", "a.example:8443"])
@pytest.mark.parametrize("tail", ["?token=S", "#S", "@x/S"])
def test_a_same_protocol_link_takes_a_query_fragment_or_user_part_whole(link, host, tail):
    """Either same-protocol branch reads on through `?`, `#` or `@`, whatever
    the host: nothing of the tail is left beside `[address]`."""
    for pre in ("", "x=", '"', "\\"):
        out = gate.without_addresses(pre + link + host + tail)
        assert "S" not in out.replace(gate.ADDRESS, ""), out
        assert gate.ADDRESS in out


@pytest.mark.parametrize("text", ["Math.PI/scale", "Example.IO/v1",
                                  "a?cfg.timeout:30", "a?printer.local:631"])
def test_the_two_deliberate_differences_are_real_and_the_only_ones(text):
    """Each was replaced by e10bdb6 and is left alone now, on purpose."""
    assert _old_spans(text), "not a difference -- e10bdb6 left it alone too"
    assert gate.without_addresses(text) == text
    assert _deliberately_left(text)


def test_what_the_model_gets_names_the_file_and_line_and_nothing_else():
    p = gate.Place(name=None, line=7, column=1,
                   snippet="load('https://api.example/x')", reason=None)
    sent = gate.for_model(p)
    assert "line 7" in sent and "name withheld" in sent
    assert "://" not in sent


def test_place_judges_and_withholds_from_one_checked_result():
    from assistant.automation.web_intelligence import session
    checked = session._search_result(addon_result(
        fileName="k9F3kq7WbQ2eZvKYlo2C8a9F3kq7WbQ2eZvK.js",
        scanWindow=SECRET + PIECE))
    p = gate.place(checked)
    assert p.name is None and p.line == 12 and p.needs_yes
